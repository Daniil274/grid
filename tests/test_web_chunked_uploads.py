"""Resumable chunked uploads: a file of any size arrives, survives a new address,
and lands in its folder without ever being copied."""

import hashlib
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import APIRouter, FastAPI, HTTPException, Request
from fastapi.testclient import TestClient

from schemas.schemas import UploadsPolicy
from web_chat.chunked_uploads import (
    SESSIONS_DIR,
    UploadSessionStore,
    create_chunked_uploads_router,
    target_for_root,
)

MB = 1024 * 1024


@pytest.fixture
def clock():
    """A clock the test moves by hand, so a session can age in a moment."""
    now = [1_700_000_000.0]
    return now, (lambda: now[0])


@pytest.fixture
def chunk_app(tmp_path, clock):
    now, tick = clock
    limits = UploadsPolicy(max_file_mb=64, max_files=3, quota_mb=8, chunk_size_mb=1, session_ttl_hours=48)
    workspaces = {}
    store = UploadSessionStore(lambda: limits, clock=tick)

    async def space(request: Request):
        user = request.headers.get("x-user")
        if user not in {"alice", "bob"}:
            raise HTTPException(status_code=401)
        workspace = tmp_path / user
        workspace.mkdir(exist_ok=True)
        workspaces[user] = workspace
        return SimpleNamespace(workspace_path=workspace)

    api = APIRouter()
    api.include_router(create_chunked_uploads_router(store, lambda: limits, current_space=space))
    app = FastAPI()
    app.include_router(api)
    return SimpleNamespace(
        client=TestClient(app, headers={"x-user": "alice"}),
        limits=limits,
        store=store,
        workspaces=workspaces,
        clock=now,
        tmp=tmp_path,
    )


def payload(size):
    """Deterministic bytes, so a wrong offset in the assembly shows."""
    return bytes((index * 7 + 3) % 251 for index in range(size))


def chunks_of(data, chunk_size):
    return [data[offset : offset + chunk_size] for offset in range(0, len(data), chunk_size)]


def open_session(client, *, filename="big.bin", size=0, fingerprint="fp-1", dir=None, **extra):
    body = {"filename": filename, "size": size, "fingerprint": fingerprint, **extra}
    if dir is not None:
        body["dir"] = dir
    return client.post("/api/workspace/uploads/sessions", json=body)


def send(client, session, data, *, index=None):
    """Send every chunk of *data*, or the one at *index*."""
    chunk_size = session["chunk_size"]
    pieces = chunks_of(data, chunk_size)
    indexes = range(len(pieces)) if index is None else [index]
    last = None
    for position in indexes:
        last = client.put(
            f"/api/workspace/uploads/sessions/{session['session_id']}/chunks/{position}",
            content=pieces[position],
        )
        assert last.status_code == 200, last.text
    return last


def test_a_file_arrives_in_chunks_and_lands_in_uploads(chunk_app):
    client, workspace = chunk_app.client, chunk_app.workspaces
    data = payload(2 * MB + 5_000)

    started = open_session(client, size=len(data))
    assert started.status_code == 201, started.text
    session = started.json()
    assert session["created"] is True
    assert session["chunk_size"] == MB
    assert session["total_chunks"] == 3
    assert session["received_chunks"] == [] and session["received_ranges"] == []
    assert session["dir"] == "uploads" and session["filename"] == "big.bin"

    send(client, session, data)
    status = client.get(f"/api/workspace/uploads/sessions/{session['session_id']}").json()
    assert status["received_chunks"] == [0, 1, 2]
    assert status["received_ranges"] == [[0, 2]]
    assert status["received_bytes"] == len(data)

    saved = client.post(f"/api/workspace/uploads/sessions/{session['session_id']}/complete")
    assert saved.status_code == 200, saved.text
    result = saved.json()
    assert result["path"] == "uploads/big.bin"
    assert result["name"] == "big.bin" and result["bytes"] == len(data)
    assert result["url"] == "/api/workspace/files/uploads/big.bin"
    assert (workspace["alice"] / "uploads" / "big.bin").read_bytes() == data
    # Nothing is copied and nothing is left behind: the part file became the file.
    assert switched_leftovers(workspace["alice"]) == []


def switched_leftovers(workspace):
    sessions = Path(workspace) / SESSIONS_DIR
    if not sessions.exists():
        return []
    return sorted(
        entry.name
        for entry in sessions.iterdir()
        if entry.name.endswith((".part", ".json")) and not entry.name.startswith(".")
    )


def test_the_whole_size_is_claimed_before_the_first_chunk(chunk_app):
    client, workspace = chunk_app.client, chunk_app.workspaces
    data = payload(3 * MB + 1)
    session = open_session(client, size=len(data)).json()
    part = Path(workspace["alice"]) / SESSIONS_DIR / f"{session['session_id']}.part"
    # fallocate or ftruncate: either way the file is the final size at once.
    assert part.stat().st_size == len(data)
    assert client.put(f"/api/workspace/uploads/sessions/{session['session_id']}/chunks/0", content=b"short").status_code == 400


def test_a_reload_and_a_new_address_find_the_same_session(chunk_app):
    client, workspaces = chunk_app.client, chunk_app.workspaces
    data = payload(2 * MB + 3)
    started = open_session(client, size=len(data), fingerprint="blake3-of-samples")
    assert started.status_code == 201
    first = started.json()
    send(client, first, data, index=0)

    # The page is reloaded from another address: same name, size and
    # fingerprint - the same session, with the chunk already counted.
    resumed = open_session(client, size=len(data), fingerprint="blake3-of-samples")
    assert resumed.status_code == 200, resumed.text
    again = resumed.json()
    assert again["created"] is False
    assert again["session_id"] == first["session_id"]
    assert again["received_chunks"] == [0]
    assert again["received_ranges"] == [[0, 0]]
    assert len(switched_leftovers(workspaces["alice"])) == 2  # .part and .json

    send(client, again, data, index=1)
    send(client, again, data, index=2)
    assert client.post(f"/api/workspace/uploads/sessions/{first['session_id']}/complete").status_code == 200
    assert (workspaces["alice"] / "uploads" / "big.bin").read_bytes() == data


def test_a_chunk_sent_twice_is_written_once(chunk_app):
    client, workspaces = chunk_app.client, chunk_app.workspaces
    data = payload(MB + 99)
    session = open_session(client, size=len(data)).json()
    send(client, session, data, index=0)
    # The answer to the first request was lost with the connection: the client retries.
    send(client, session, data, index=0)
    status = client.get(f"/api/workspace/uploads/sessions/{session['session_id']}").json()
    assert status["received_chunks"] == [0]
    assert status["received_bytes"] == MB
    send(client, session, data, index=1)
    assert client.post(f"/api/workspace/uploads/sessions/{session['session_id']}/complete").status_code == 200
    assert (workspaces["alice"] / "uploads" / "big.bin").read_bytes() == data


def test_a_chunk_must_match_its_digest(chunk_app):
    client = chunk_app.client
    data = payload(MB)
    session = open_session(client, size=len(data)).json()
    url = f"/api/workspace/uploads/sessions/{session['session_id']}/chunks/0"
    wrong = client.put(url, content=data, headers={"X-Chunk-Sha256": hashlib.sha256(b"other").hexdigest()})
    assert wrong.status_code == 400
    assert "X-Chunk-Sha256" in wrong.json()["detail"]
    status = client.get(f"/api/workspace/uploads/sessions/{session['session_id']}").json()
    assert status["received_chunks"] == []
    right = client.put(url, content=data, headers={"X-Chunk-Sha256": hashlib.sha256(data).hexdigest()})
    assert right.status_code == 200, right.text
    assert right.json()["received_chunks"] == [0]


def test_uploads_still_in_flight_count_against_the_quota(chunk_app):
    client = chunk_app.client
    limits = chunk_app.limits
    limits.quota_mb = 4
    assert open_session(client, filename="one.bin", size=3 * MB).status_code == 201
    reserved = open_session(client, filename="two.bin", size=3 * MB)
    assert reserved.status_code == 413, reserved.text
    assert "still uploading" in reserved.json()["detail"]
    # A file that fits beside the reservation still goes through.
    assert open_session(client, filename="three.bin", size=MB).status_code == 201


def test_a_file_over_the_limit_is_refused_at_the_start(chunk_app):
    client = chunk_app.client
    chunk_app.limits.max_file_mb = 2
    refused = open_session(client, size=3 * MB)
    assert refused.status_code == 400
    assert "larger than 2 MB" in refused.json()["detail"]


def test_a_file_cannot_be_finished_with_chunks_missing(chunk_app):
    client = chunk_app.client
    data = payload(2 * MB + 1)
    session = open_session(client, size=len(data)).json()
    send(client, session, data, index=0)
    early = client.post(f"/api/workspace/uploads/sessions/{session['session_id']}/complete")
    assert early.status_code == 400
    assert "2 of 3 chunks are still missing" in early.json()["detail"]
    assert not (chunk_app.workspaces["alice"] / "uploads" / "big.bin").exists()


def test_giving_up_removes_the_bytes(chunk_app):
    client, workspaces = chunk_app.client, chunk_app.workspaces
    data = payload(MB)
    session = open_session(client, size=len(data)).json()
    send(client, session, data)
    dropped = client.delete(f"/api/workspace/uploads/sessions/{session['session_id']}")
    assert dropped.status_code == 204
    assert switched_leftovers(workspaces["alice"]) == []
    assert client.get(f"/api/workspace/uploads/sessions/{session['session_id']}").status_code == 404
    # Deleting twice is not an error: the client may not know the first answer.
    assert client.delete(f"/api/workspace/uploads/sessions/{session['session_id']}").status_code == 204


def test_a_ping_says_how_far_the_file_got(chunk_app):
    client = chunk_app.client
    data = payload(2 * MB + 1)
    session = open_session(client, size=len(data)).json()
    send(client, session, data, index=1)
    ping = client.head(f"/api/workspace/uploads/sessions/{session['session_id']}")
    assert ping.status_code == 200
    assert ping.content == b""
    assert ping.headers["x-upload-total-chunks"] == "3"
    assert ping.headers["x-upload-received-chunks"] == "1"
    assert ping.headers["x-upload-chunk-size"] == str(MB)
    assert ping.headers["x-upload-size"] == str(len(data))
    assert client.head("/api/workspace/uploads/sessions/" + "0" * 32).status_code == 404


def test_a_named_folder_gets_the_file_too(chunk_app):
    client = chunk_app.client
    (chunk_app.tmp / "alice" / "docs").mkdir(parents=True)
    data = payload(MB + 10)
    session = open_session(client, size=len(data), dir="docs").json()
    assert session["dir"] == "docs"
    send(client, session, data)
    # The finishing request need not repeat ``dir``: the session knows its folder.
    saved = client.post(f"/api/workspace/uploads/sessions/{session['session_id']}/complete").json()
    assert saved["path"] == "docs/big.bin"
    assert (chunk_app.tmp / "alice" / "docs" / "big.bin").read_bytes() == data


def test_an_existing_file_is_never_replaced(chunk_app):
    client, workspaces = chunk_app.client, chunk_app.workspaces
    data = payload(MB)
    for _ in range(2):
        session = open_session(client, size=len(data)).json()
        send(client, session, data)
        client.post(f"/api/workspace/uploads/sessions/{session['session_id']}/complete")
    names = sorted(entry.name for entry in (workspaces["alice"] / "uploads").iterdir())
    assert names == ["big (2).bin", "big.bin"]
    assert (workspaces["alice"] / "uploads" / "big (2).bin").read_bytes() == data


def test_a_session_of_another_user_is_not_visible(chunk_app):
    client = chunk_app.client
    session = open_session(client, size=MB).json()
    other = chunk_app.client.get(
        f"/api/workspace/uploads/sessions/{session['session_id']}", headers={"x-user": "bob"}
    )
    assert other.status_code == 404
    assert client.get("/api/workspace/uploads/sessions/not-a-session").status_code == 404


def test_a_session_nobody_touched_is_swept_away(chunk_app):
    client, clock = chunk_app.client, chunk_app.clock
    old = open_session(client, filename="forgotten.bin", size=MB, fingerprint="old").json()
    send(client, old, payload(MB))
    clock[0] += 49 * 3600
    # Any request to that space sweeps it, and a new file may take the room back.
    fresh = open_session(client, filename="new.bin", size=MB, fingerprint="new")
    assert fresh.status_code == 201
    assert client.get(f"/api/workspace/uploads/sessions/{old['session_id']}").status_code == 404
    assert switched_leftovers(chunk_app.workspaces["alice"]) == [
        f"{fresh.json()['session_id']}.json",
        f"{fresh.json()['session_id']}.part",
    ]
    # The same fingerprint starts over rather than resuming bytes that are gone.
    assert chunk_app.store.gc() == 0


def test_a_public_space_uses_the_same_store(tmp_path):
    root = tmp_path / "public"
    root.mkdir()
    limits = UploadsPolicy(max_file_mb=16, quota_mb=64, chunk_size_mb=1)
    store = UploadSessionStore(lambda: limits)
    api = APIRouter()
    api.include_router(
        create_chunked_uploads_router(
            store,
            lambda: limits,
            current_space=lambda: None,
            resolve=lambda space, context, directory: target_for_root(root, directory),
        )
    )
    app = FastAPI()
    app.include_router(api)
    client = TestClient(app)

    data = payload(MB + 7)
    session = open_session(client, filename="shared.bin", size=len(data)).json()
    assert session["created"] is True
    send(client, session, data)
    saved = client.post(f"/api/workspace/uploads/sessions/{session['session_id']}/complete").json()
    assert saved["path"] == "uploads/shared.bin"
    assert (root / "uploads" / "shared.bin").read_bytes() == data


def test_the_store_sweeps_a_space_it_has_served(chunk_app, tmp_path):
    client = chunk_app.client
    session = open_session(client, size=MB).json()
    assert chunk_app.store.gc() == 0
    chunk_app.clock[0] += 48 * 3600 + 1
    assert chunk_app.store.gc() == 1
    assert switched_leftovers(chunk_app.workspaces["alice"]) == []
    assert client.get(f"/api/workspace/uploads/sessions/{session['session_id']}").status_code == 404


def test_a_disk_that_cannot_reserve_still_takes_the_file(chunk_app, monkeypatch):
    """A filesystem without posix_fallocate: the file is stretched instead, and
    the upload goes on exactly as before."""
    import errno
    import os

    def refuse(fd, offset, length):
        raise OSError(errno.EOPNOTSUPP, "Operation not supported")

    monkeypatch.setattr(os, "posix_fallocate", refuse, raising=False)
    client, workspace = chunk_app.client, chunk_app.workspaces
    data = payload(MB + 11)
    session = open_session(client, size=len(data)).json()
    part = Path(workspace["alice"]) / SESSIONS_DIR / f"{session['session_id']}.part"
    assert part.stat().st_size == len(data)
    send(client, session, data)
    assert client.post(f"/api/workspace/uploads/sessions/{session['session_id']}/complete").status_code == 200
    assert (workspace["alice"] / "uploads" / "big.bin").read_bytes() == data


def test_a_full_disk_is_refused_before_the_first_chunk(chunk_app, monkeypatch):
    import errno
    import os

    def refuse(fd, offset, length):
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(os, "posix_fallocate", refuse, raising=False)
    client, workspace = chunk_app.client, chunk_app.workspaces
    refused = open_session(client, filename="huge.bin", size=3 * MB)
    assert refused.status_code == 400
    assert "Not enough room" in refused.json()["detail"]
    # A refused session leaves nothing behind: no record, no bytes.
    assert switched_leftovers(workspace["alice"]) == []


def test_an_index_outside_the_file_is_refused(chunk_app):
    client = chunk_app.client
    data = payload(MB)
    session = open_session(client, size=len(data)).json()
    url = f"/api/workspace/uploads/sessions/{session['session_id']}/chunks/"
    assert client.put(url + "1", content=data).status_code == 400
    assert client.put(url + "-1", content=data).status_code in (400, 404, 422)


def test_chunks_sent_at_the_same_time_all_arrive(chunk_app):
    """A browser uploads a few chunks in parallel; the record is updated by each
    of them and none of the marks is lost."""
    from concurrent.futures import ThreadPoolExecutor

    store = chunk_app.store
    workspace = chunk_app.workspaces
    session = open_session(chunk_app.client, filename="parallel.bin", size=4 * MB).json()
    target = target_for_root(Path(workspace["alice"]), None)
    data = chunks_of(payload(4 * MB), session["chunk_size"])

    with ThreadPoolExecutor(max_workers=4) as pool:
        list(
            pool.map(
                lambda pair: store.write_chunk(target, session["session_id"], *pair),
                list(enumerate(data)),
            )
        )
    status = store.status(target, session["session_id"])
    assert status["received_chunks"] == [0, 1, 2, 3]
    saved = store.complete(target, session["session_id"])
    assert (Path(workspace["alice"]) / saved["path"]).read_bytes() == payload(4 * MB)


def test_an_empty_file_needs_no_chunks(chunk_app):
    client, workspace = chunk_app.client, chunk_app.workspaces
    session = open_session(client, filename="empty.txt", size=0).json()
    assert session["total_chunks"] == 0
    saved = client.post(f"/api/workspace/uploads/sessions/{session['session_id']}/complete")
    assert saved.status_code == 200, saved.text
    assert saved.json()["bytes"] == 0
    assert (workspace["alice"] / "uploads" / "empty.txt").read_bytes() == b""


def test_a_finished_file_takes_room_from_the_next_one(chunk_app):
    """A chunked upload is measured by the same quota a plain upload is: what
    already landed in the folder counts."""
    client = chunk_app.client
    chunk_app.limits.quota_mb = 4
    data = payload(3 * MB)
    session = open_session(client, filename="first.bin", size=len(data)).json()
    send(client, session, data)
    assert client.post(f"/api/workspace/uploads/sessions/{session['session_id']}/complete").status_code == 200
    again = open_session(client, filename="second.bin", size=3 * MB)
    assert again.status_code == 413
    assert "are used" in again.json()["detail"]


def test_the_default_chunk_is_eight_megabytes_for_a_policy_that_predates_it(tmp_path):
    """A policy written before chunked uploads says nothing about a chunk size;
    the file is then cut small enough that a phone's uplink shows movement."""
    from web_chat.chunked_uploads import DEFAULT_CHUNK_MB

    assert DEFAULT_CHUNK_MB == 8
    legacy = SimpleNamespace(enabled=True, max_file_mb=64, quota_mb=64)
    store = UploadSessionStore(lambda: legacy)
    root = tmp_path / "space"
    root.mkdir()
    target = target_for_root(root, None)
    session, created = store.open_session(target, filename="movie.mov", size=16 * MB, fingerprint="fp")
    assert created is True
    assert session["chunk_size"] == 8 * MB
    assert session["total_chunks"] == 2


def test_a_client_may_ask_for_smaller_chunks_but_never_larger(chunk_app):
    """The client asks for what its uplink can carry; the server's policy is the
    ceiling, and a request over it is clamped, not refused."""
    client = chunk_app.client
    smaller = open_session(client, size=2 * MB, chunk_size_mb=1).json()
    assert smaller["chunk_size"] == MB
    over = open_session(client, filename="other.bin", size=2 * MB, chunk_size_mb=4).json()
    assert over["chunk_size"] == MB  # the policy's, not the four asked for


def test_a_session_keeps_the_chunk_size_it_was_opened_with(tmp_path):
    """The half-sent 3.3 GB upload on the server was cut in 16 MiB pieces; a
    client that now asks for 4 MiB must be given the session as it stands, not a
    new one whose old chunks would land at the wrong offsets."""
    limits = UploadsPolicy(max_file_mb=64, quota_mb=256, chunk_size_mb=16)
    store = UploadSessionStore(lambda: limits)
    root = tmp_path / "space"
    root.mkdir()
    target = target_for_root(root, None)

    first, created = store.open_session(
        target, filename="20260620_201647.MOV", size=48 * MB, fingerprint="fp", chunk_size_mb=16
    )
    assert created is True and first["chunk_size"] == 16 * MB

    for asked in (4, 16, None):
        again, made = store.open_session(
            target,
            filename="20260620_201647.MOV",
            size=48 * MB,
            fingerprint="fp",
            chunk_size_mb=asked,
        )
        assert made is False
        assert again["session_id"] == first["session_id"]
        assert again["chunk_size"] == 16 * MB
        assert again["total_chunks"] == 3
