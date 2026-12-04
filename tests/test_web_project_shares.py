"""A project shared by a link: its store, its guests, its space and its chats.

No server and no browser here: the store, the resolver that keeps a public
project away from the owner's ``/user``, and the sanitizer that turns a live
chat into a page a link may show.
"""

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from schemas.schemas import ContextMessage
from web_chat.project_shares import (
    CONTRIBUTOR,
    DEFAULT_MAX_FILE_MB,
    DEFAULT_QUOTA_MB,
    TOKEN,
    VIEWER,
    GuestMember,
    ProjectShareError,
    ProjectShareStore,
    build_public_project_chat_snapshot,
    build_public_project_snapshot,
    project_conversation_ids,
    resolve_project_space_root,
)


def store(tmp_path):
    return ProjectShareStore(tmp_path / "shares")


# -- the store ----------------------------------------------------------------


def test_publish_creates_a_link_in_its_own_subdirectory(tmp_path):
    shares = store(tmp_path)
    share = shares.publish_or_update("u1", "prj-aaaa", title="Grid", description="the project")
    assert TOKEN.match(share.token)
    assert share.path == f"/p/{share.token}"
    assert share.mode == VIEWER
    assert share.max_file_mb == DEFAULT_MAX_FILE_MB == 32 * 1024
    assert share.quota_mb == DEFAULT_QUOTA_MB == 1024 * 1024
    assert share.invite_code_hash is None and share.guests == {}
    # The chat shares keep the parent directory; projects never mix with them.
    assert (shares.directory / f"{share.token}.json").is_file()
    assert shares.directory == shares.root / "projects"
    assert list(shares.root.glob("*.json")) == []

    again = ProjectShareStore(tmp_path / "shares")
    loaded = again.get(share.token)
    assert loaded is not None and loaded.project_id == "prj-aaaa" and loaded.title == "Grid"
    assert again.state_for_project("u1", "prj-aaaa")["shared"] is True
    assert again.state_for_project("u1", "prj-other") == {"shared": False}


def test_publishing_twice_keeps_the_token_and_its_created_at(tmp_path):
    shares = store(tmp_path)
    first = shares.publish_or_update("u1", "prj-aaaa", title="Grid")
    second = shares.publish_or_update("u1", "prj-aaaa", title="Grid v2", description="new")
    assert second.token == first.token
    assert second.created_at == first.created_at
    assert second.title == "Grid v2" and second.description == "new"
    assert len(shares.shares()) == 1


def test_a_viewer_link_cannot_upload_or_host_guests(tmp_path):
    shares = store(tmp_path)
    with pytest.raises(ProjectShareError):
        shares.publish_or_update("u1", "prj-aaaa", mode=VIEWER, allow_uploads=True)
    with pytest.raises(ProjectShareError):
        shares.publish_or_update("u1", "prj-aaaa", mode=VIEWER, allow_guest_chat=True)
    with pytest.raises(ProjectShareError):
        shares.publish_or_update("u1", "prj-aaaa", mode="owner")


def test_a_contributor_link_carries_its_limits(tmp_path):
    shares = store(tmp_path)
    share = shares.publish_or_update(
        "u1",
        "prj-aaaa",
        mode=CONTRIBUTOR,
        allow_uploads=True,
        allow_guest_chat=True,
        include_subprojects=True,
        max_file_mb=512,
        quota_mb=4096,
    )
    assert share.writable and share.allow_guest_chat and share.include_subprojects
    assert (share.max_file_mb, share.quota_mb) == (512, 4096)
    with pytest.raises(ProjectShareError):
        shares.publish_or_update("u1", "prj-aaaa", mode=CONTRIBUTOR, max_file_mb=9000, quota_mb=100)
    with pytest.raises(ProjectShareError):
        shares.publish_or_update("bad/id", "prj-aaaa")


def test_rotate_revoke_and_remove_several(tmp_path):
    shares = store(tmp_path)
    share = shares.publish_or_update("u1", "prj-aaaa")
    rotated = shares.rotate_token("u1", "prj-aaaa")
    assert rotated.token != share.token
    assert shares.get(share.token) is None
    assert shares.get(rotated.token) is not None
    assert shares.state_for_project("u1", "prj-aaaa")["token"] == rotated.token

    assert shares.revoke_project("u1", "prj-aaaa") is True
    assert shares.revoke_project("u1", "prj-aaaa") is False
    assert shares.get(rotated.token) is None

    shares.publish_or_update("u1", "prj-bbbb")
    shares.publish_or_update("u1", "prj-cccc")
    assert shares.remove_projects("u1", ["prj-bbbb", "prj-cccc"]) == 2
    assert shares.shares() == []


def test_an_expired_link_answers_nothing(tmp_path):
    shares = store(tmp_path)
    share = shares.publish_or_update("u1", "prj-aaaa", expires_at="2999-01-01T00:00:00+00:00")
    assert shares.get(share.token) is not None
    with pytest.raises(ProjectShareError):
        shares.publish_or_update("u1", "prj-aaaa", expires_at="2000-01-01T00:00:00+00:00")

    # A link whose expiry has passed is not served, even from its own file.
    path = shares.directory / f"{share.token}.json"
    stored = json.loads(path.read_text(encoding="utf-8"))
    stored["expires_at"] = "2000-01-01T00:00:00+00:00"
    path.write_text(json.dumps(stored), encoding="utf-8")
    assert shares.get(share.token) is None
    assert shares.state_for_project("u1", "prj-aaaa") == {"shared": False}


def test_a_link_is_never_a_path_token(tmp_path):
    shares = store(tmp_path)
    share = shares.publish_or_update("u1", "prj-aaaa")
    for bad in ("", "../" + share.token, share.token[:-1], "x" * 65):
        assert shares.get(bad) is None


# -- guests -------------------------------------------------------------------


def test_a_guest_needs_the_invite_code_and_gets_a_salted_token(tmp_path):
    shares = store(tmp_path)
    share = shares.publish_or_update(
        "u1",
        "prj-aaaa",
        mode=CONTRIBUTOR,
        allow_uploads=True,
        allow_guest_chat=True,
        invite_code="INVITE-123",
    )
    assert share.invite_required
    assert shares.verify_invite_and_mint_guest(share.token, "wrong", "Alice") is None

    minted = shares.verify_invite_and_mint_guest(share.token, "INVITE-123", "  Alice   Smith ")
    assert minted is not None
    updated, guest, guest_token = minted
    assert isinstance(guest, GuestMember)
    assert guest.display_name == "Alice Smith" and guest.guest_id.startswith("gst-")
    assert guest.guest_token_hash.startswith("sha256$")
    assert guest_token not in json.dumps(updated.to_dict(), ensure_ascii=False)
    assert "INVITE-123" not in json.dumps(updated.to_dict(), ensure_ascii=False)

    # Nothing is bound to an address: the same token authenticates from anywhere.
    assert shares.authenticate_guest(share.token, guest_token).guest_id == guest.guest_id
    assert shares.authenticate_guest(share.token, "not-the-token") is None
    assert shares.authenticate_guest("unknown", guest_token) is None


def test_guessing_the_code_is_slowed_down(tmp_path):
    shares = store(tmp_path)
    share = shares.publish_or_update(
        "u1", "prj-aaaa", mode=CONTRIBUTOR, allow_guest_chat=True, invite_code="1234"
    )
    for _ in range(5):
        assert shares.verify_invite_and_mint_guest(share.token, "0000", "Alice") is None
    # Past the limit even the right code is refused until the window passes.
    assert shares.verify_invite_and_mint_guest(share.token, "1234", "Alice") is None
    assert shares.attempts.retry_after(f"invite:{share.token}") > 0


def test_a_contributor_without_a_code_lets_a_guest_in(tmp_path):
    shares = store(tmp_path)
    share = shares.publish_or_update("u1", "prj-aaaa", mode=CONTRIBUTOR, allow_guest_chat=True)
    minted = shares.verify_invite_and_mint_guest(share.token, None, "")
    assert minted is not None and minted[1].display_name == "Guest"
    # The same name rejoins under the same member, with a fresh token.
    again = shares.verify_invite_and_mint_guest(share.token, None, "Guest")
    assert again is not None and again[1].guest_id == minted[1].guest_id
    assert len(again[0].guests) == 1


def test_a_viewer_link_never_mints_a_guest_and_guest_revocation_works(tmp_path):
    shares = store(tmp_path)
    viewer = shares.publish_or_update("u1", "prj-aaaa")
    assert shares.verify_invite_and_mint_guest(viewer.token, None, "Alice") is None

    share = shares.publish_or_update("u1", "prj-bbbb", mode=CONTRIBUTOR, allow_guest_chat=True)
    _updated, guest, guest_token = shares.verify_invite_and_mint_guest(share.token, None, "Alice")
    assert shares.authenticate_guest(share.token, guest_token) is not None
    assert shares.revoke_guest("u1", "prj-bbbb", guest.guest_id) is True
    assert shares.authenticate_guest(share.token, guest_token) is None
    assert shares.revoke_guest("u1", "prj-bbbb", guest.guest_id) is False


def test_an_edited_share_keeps_its_guests_and_updates_the_code(tmp_path):
    shares = store(tmp_path)
    share = shares.publish_or_update("u1", "prj-aaaa", mode=CONTRIBUTOR, allow_guest_chat=True, invite_code="one")
    _updated, guest, _token = shares.verify_invite_and_mint_guest(share.token, "one", "Alice")

    kept = shares.publish_or_update("u1", "prj-aaaa", mode=CONTRIBUTOR, allow_guest_chat=True, title="T")
    assert list(kept.guests) == [guest.guest_id]
    assert shares.verify_invite_and_mint_guest(kept.token, "one", "Alice 2") is not None

    replaced = shares.publish_or_update("u1", "prj-aaaa", mode=CONTRIBUTOR, allow_guest_chat=True, invite_code="two")
    assert shares.verify_invite_and_mint_guest(replaced.token, "one", "Alice 3") is None
    assert shares.verify_invite_and_mint_guest(replaced.token, "two", "Alice 3") is not None

    cleared = shares.publish_or_update("u1", "prj-aaaa", mode=CONTRIBUTOR, allow_guest_chat=True, invite_code="")
    assert cleared.invite_code_hash is None


# -- the project's space ------------------------------------------------------


class LayoutSpace:
    def __init__(self, root: Path):
        self.user_id = "u1"
        self.layout = SimpleNamespace(project_spaces=root / "records" / "projects")
        self.workspace_path = None


class SingleUserSpace:
    def __init__(self, root: Path):
        self.user_id = "default_user"
        self.layout = None
        self.conversations_path = root / "data" / "conversations.json"
        self.workspace_path = root / "user"


def test_a_space_with_a_layout_uses_its_project_spaces(tmp_path):
    space = LayoutSpace(tmp_path)
    root = resolve_project_space_root(space, "prj-aaaa")
    assert root == tmp_path / "records" / "projects" / "prj-aaaa"
    assert root.is_dir()
    with pytest.raises(ProjectShareError):
        resolve_project_space_root(space, "../u1")


def test_a_single_user_project_space_is_isolated_from_user(tmp_path):
    space = SingleUserSpace(tmp_path)
    fallback = tmp_path / "data"
    root = resolve_project_space_root(space, "prj-aaaa", fallback)
    assert root == tmp_path / "data" / "project_spaces" / "default_user" / "prj-aaaa"
    assert root.is_dir()
    assert (tmp_path / "user") not in root.parents

    # Without a fallback the data directory of the space is used, still outside /user.
    without = resolve_project_space_root(space, "prj-bbbb")
    assert without == tmp_path / "data" / "project_spaces" / "default_user" / "prj-bbbb"


def test_an_isolated_root_inside_the_users_workspace_is_refused(tmp_path):
    space = SingleUserSpace(tmp_path)
    with pytest.raises(ProjectShareError):
        resolve_project_space_root(space, "prj-aaaa", fallback_root=tmp_path / "user")


class LiveSingleUserSpace:
    """The real single-user space: its records live *inside* the one workspace
    (``<workspace>/logs``, web_chat.space.single_user_records), so the project's
    public space cannot be put beside them without landing in ``/user``."""

    def __init__(self, root: Path):
        self.user_id = "default_user"
        self.layout = None
        self.workspace_path = root / "workspace"
        self.conversations_path = root / "workspace" / "logs" / "context.json"


def test_a_real_single_user_space_keeps_its_project_files_out_of_the_workspace(tmp_path, monkeypatch):
    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    (tmp_path / "workspace" / "logs").mkdir(parents=True)
    space = LiveSingleUserSpace(tmp_path)

    root = resolve_project_space_root(space, "prj-aaaa")

    assert root == home / ".grid" / "project_spaces" / "default_user" / "prj-aaaa"
    assert root.is_dir()
    assert space.workspace_path.resolve() not in root.parents


# -- chats --------------------------------------------------------------------


def message(role, text, *, kind=None, metadata=None, timestamp="2026-01-01T00:00:00+00:00"):
    data = dict(metadata or {})
    if kind:
        data["kind"] = kind
    return ContextMessage(role=role, content=text, timestamp=timestamp, metadata=data)


class Conversations:
    def __init__(self, views):
        self.views = views

    def conversation_view(self, context_id):
        return self.views.get(context_id)

    def conversation_rows(self):
        return [
            {"id": context_id, "metadata": view.get("metadata") or {}}
            for context_id, view in self.views.items()
        ]


def space_with(views):
    space = SimpleNamespace(
        user_id="u1",
        layout=None,
        conversations=Conversations(views),
        conversations_by_project=lambda: {
            project: [
                context
                for context, view in views.items()
                if (view.get("metadata") or {}).get("project_id") == project
            ]
            for project in {(view.get("metadata") or {}).get("project_id") for view in views.values()}
        },
        project_store=SimpleNamespace(
            list=lambda: [
                SimpleNamespace(id="prj-root", parent_id=None),
                SimpleNamespace(id="prj-child", parent_id="prj-root"),
                SimpleNamespace(id="prj-grand", parent_id="prj-child"),
                SimpleNamespace(id="prj-other", parent_id=None),
            ]
        ),
    )
    return space


def a_view(*messages, project_id="prj-root", title="Grid"):
    return {
        "id": "ctx-1",
        "messages": list(messages),
        "metadata": {"project_id": project_id, "title": title},
        "updated_at": "2026-01-02T00:00:00+00:00",
    }


def test_a_public_chat_keeps_answers_and_drops_raw_tool_output():
    token = "a" * 24
    view = a_view(
        message("system", "The system prompt with a secret key sk-live"),
        message("user", "look at [/api/workspace/files/project/src/app.py](here)"),
        message("assistant", "done", kind="tool_result"),
        message("assistant", "done: /api/workspace/files/project/src/app.py"),
        message("assistant", "my private /api/workspace/files/user/notes.md and /user/notes.md"),
        message("assistant", "Tool result of shell: exit 1"),
        message("user", "hello", metadata={"guest_name": "Alice"}),
    )
    space = space_with({"ctx-1": view})
    snapshot = build_public_project_chat_snapshot(space, "ctx-1", token)
    assert snapshot is not None
    text = json.dumps(snapshot, ensure_ascii=False)
    assert "sk-live" not in text
    assert "Tool result of shell" not in text
    assert "/user" not in text
    assert f"/api/public/projects/{token}/files/src/app.py" in text

    contents = [entry["content"] for entry in snapshot["messages"]]
    assert all("Tool result" not in content for content in contents)
    guests = [entry for entry in snapshot["messages"] if entry.get("guest")]
    assert guests and guests[0]["author"] == "Alice" and guests[0]["role"] == "user"
    # The model's private trace never leaves: no step ever reaches the page.
    assert all("trace" not in entry and "ui" not in entry for entry in snapshot["messages"])
    assert snapshot["files_base"] == f"/api/public/projects/{token}/files"


def test_a_public_chat_of_an_unknown_context_is_none():
    space = space_with({})
    assert build_public_project_chat_snapshot(space, "ctx-ghost", "a" * 24) is None
    with pytest.raises(ProjectShareError):
        build_public_project_chat_snapshot(space, "ctx-ghost", "../bad")


def test_project_chats_include_subprojects_only_when_asked():
    space = space_with(
        {
            "ctx-root": a_view(message("user", "root"), project_id="prj-root"),
            "ctx-child": a_view(message("user", "child"), project_id="prj-child"),
            "ctx-grand": a_view(message("user", "grand"), project_id="prj-grand"),
            "ctx-other": a_view(message("user", "other"), project_id="prj-other"),
        }
    )
    assert project_conversation_ids(space, "prj-root") == ["ctx-root"]
    assert set(project_conversation_ids(space, "prj-root", include_subprojects=True)) == {
        "ctx-root",
        "ctx-child",
        "ctx-grand",
    }


def test_the_whole_published_project_carries_its_chats(tmp_path):
    shares = store(tmp_path)
    share = shares.publish_or_update(
        "u1", "prj-root", title="Grid", mode=CONTRIBUTOR, allow_uploads=True, include_subprojects=True
    )
    space = space_with(
        {
            "ctx-root": a_view(message("user", "root")),
            "ctx-child": a_view(message("user", "child"), project_id="prj-child"),
        }
    )
    snapshot = build_public_project_snapshot(space, share)
    assert snapshot["token"] == share.token
    assert snapshot["chat_count"] == 2
    assert snapshot["files_base"] == f"/api/public/projects/{share.token}/files"
    assert {chat["context_id"] for chat in snapshot["chats"]} == {"ctx-root", "ctx-child"}
