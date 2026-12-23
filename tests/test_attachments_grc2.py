"""Защищённые холодные копии: chunked AEAD blob codec и opt-in адаптеры.

Живой workspace (uploads/, файлы агентов) остаётся plaintext-by-design.
Шифруются только архивные копии вне него: chunked AEAD (GRC2 на chunk),
самодостаточный зашифрованный manifest, атомарная запись/финализация,
очистка .part/.tmp после сбоев.
"""

import base64
import hashlib
import io
import os
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import APIRouter, FastAPI, HTTPException, Request
from fastapi.testclient import TestClient
from PIL import Image

from core.checkpoints import Checkpoints
from core.crypto import (
    CryptoError,
    EnvelopeBindingError,
    EnvelopeCodec,
    EnvelopeDecryptError,
    Keyring,
    StaticKeyProvider,
    StoreType,
)
from schemas.schemas import ImageProcessingConfig, UploadsPolicy
from web_chat.attachments import ImageAttachment, save_images
from web_chat.chunked_uploads import (
    CHUNK_SUFFIX,
    SESSIONS_DIR,
    UploadSessionStore,
    target_for_root,
)
from web_chat.uploads import (
    BlobError,
    ChunkedBlobCodec,
    ColdBlobStore,
    cleanup_stale_parts,
    register_upload_routes,
)

MB = 1024 * 1024


@pytest.fixture
def keyring(tmp_path):
    ring = Keyring(tmp_path / "keys.sqlite", StaticKeyProvider.generate())
    yield ring
    ring.close()


@pytest.fixture
def store_codec(keyring):
    return EnvelopeCodec(keyring, user_id="alice", scope="store")


@pytest.fixture
def blob_codec(store_codec):
    return ChunkedBlobCodec(store_codec, store_type=StoreType.UPLOADS, chunk_size=64)


# -- chunked blob codec ------------------------------------------------------


def test_blob_roundtrip_bytes_file_and_no_plaintext(blob_codec, tmp_path):
    data = bytes(range(256)) * 3 + b"tail-marker"
    blob = blob_codec.seal_bytes(data, blob_id="blob-1")
    assert data[:64] not in blob
    assert b"tail-marker" not in blob
    assert blob_codec.open_bytes(blob, blob_id="blob-1") == data

    source = tmp_path / "source.bin"
    source.write_bytes(data)
    dest = tmp_path / "cold" / "blob.blob"
    summary = blob_codec.seal_file(source, dest, blob_id="blob-file")
    assert summary["chunk_count"] == (len(data) + 63) // 64
    assert summary["plaintext_size"] == len(data)
    assert summary["plaintext_sha256"] == hashlib.sha256(data).hexdigest()
    assert data[:64] not in dest.read_bytes()
    assert list(dest.parent.glob("*.part")) == []

    manifest = blob_codec.manifest_of(dest, blob_id="blob-file")
    assert manifest["chunk_count"] == summary["chunk_count"]
    assert manifest["plaintext_sha256"] == summary["plaintext_sha256"]

    out = tmp_path / "restored.bin"
    blob_codec.open_file(dest, out, blob_id="blob-file")
    assert out.read_bytes() == data
    assert list(out.parent.glob("*.part")) == []

    empty = tmp_path / "empty.bin"
    empty.write_bytes(b"")
    empty_blob = blob_codec.seal_bytes(b"", blob_id="empty")
    assert blob_codec.open_bytes(empty_blob, blob_id="empty") == b""
    empty_summary = blob_codec.seal_file(empty, tmp_path / "empty.blob", blob_id="empty-file")
    assert empty_summary["chunk_count"] == 0


def test_chunk_order_duplicate_tamper_and_binding_are_rejected(blob_codec, store_codec, tmp_path):
    data = b"A" * 64 + b"B" * 64 + b"C" * 64
    source = tmp_path / "three.bin"
    source.write_bytes(data)
    path = tmp_path / "three.blob"
    blob_codec.seal_file(source, path, blob_id="three")
    container = path.read_bytes()
    manifest = blob_codec.manifest_of(path, blob_id="three")
    chunks = manifest["chunks"]
    assert len(chunks) == 3

    def with_patch(patched: bytes) -> Path:
        out = tmp_path / f"bad-{len(list(tmp_path.glob('bad-*')))}.blob"
        out.write_bytes(patched)
        return out

    # Перестановка chunk 0 и chunk 1 ломает AAD-привязку record_id.
    swapped = bytearray(container)
    a = chunks[0]
    b = chunks[1]
    swapped[a["offset"]: a["offset"] + a["length"]] = container[b["offset"]: b["offset"] + b["length"]]
    swapped[b["offset"]: b["offset"] + b["length"]] = container[a["offset"]: a["offset"] + a["length"]]
    with pytest.raises(CryptoError):
        blob_codec.open_file(with_patch(bytes(swapped)), blob_id="three")

    # Дублирование chunk 0 на месте chunk 1.
    dup = bytearray(container)
    dup[b["offset"]: b["offset"] + b["length"]] = container[a["offset"]: a["offset"] + a["length"]]
    with pytest.raises(CryptoError):
        blob_codec.open_file(with_patch(bytes(dup)), blob_id="three")

    # Порча байта шифртекста chunk.
    tampered = bytearray(container)
    tampered[a["offset"] + a["length"] - 1] ^= 0x01
    with pytest.raises(EnvelopeDecryptError):
        blob_codec.open_file(with_patch(bytes(tampered)), blob_id="three")

    # Порча manifest / усечение / лишний хвост.
    manifest_offset = manifest["chunks"][-1]["offset"] + manifest["chunks"][-1]["length"]
    bad_manifest = bytearray(container)
    bad_manifest[manifest_offset + 5] ^= 0x01
    with pytest.raises(CryptoError):
        blob_codec.open_file(with_patch(bytes(bad_manifest)), blob_id="three")
    with pytest.raises(BlobError):
        blob_codec.open_file(with_patch(container[:-1]), blob_id="three")
    with pytest.raises(BlobError):
        blob_codec.open_file(with_patch(container + b"X"), blob_id="three")

    # Чужой blob_id / чужой пользователь.
    with pytest.raises(EnvelopeBindingError):
        blob_codec.open_file(path, blob_id="other")
    bob = ChunkedBlobCodec(
        EnvelopeCodec(store_codec.keyring, user_id="bob", scope="store"),
        store_type=StoreType.UPLOADS,
        chunk_size=64,
    )
    with pytest.raises(EnvelopeBindingError):
        bob.open_file(path, blob_id="three")


def test_crash_during_seal_or_open_leaves_no_part_and_no_target(blob_codec, tmp_path, monkeypatch):
    source = tmp_path / "source.bin"
    source.write_bytes(b"x" * 300)
    dest = tmp_path / "cold" / "out.blob"

    real_seal = blob_codec.seal_chunk
    calls = {"n": 0}

    def failing_seal(blob_id, index, data, *, rev=None):
        calls["n"] += 1
        if calls["n"] == 2:
            raise RuntimeError("crash while sealing")
        return real_seal(blob_id, index, data)

    monkeypatch.setattr(blob_codec, "seal_chunk", failing_seal)
    with pytest.raises(RuntimeError):
        blob_codec.seal_file(source, dest, blob_id="crash-seal")
    assert not dest.exists()
    assert list(dest.parent.iterdir()) == []

    # Валидный контейнер, затем сбой на втором chunk при расшифровке.
    monkeypatch.setattr(blob_codec, "seal_chunk", real_seal)
    blob_codec.seal_file(source, dest, blob_id="crash-open")
    real_open = blob_codec.open_chunk
    calls["n"] = 0

    def failing_open(blob_id, index, blob):
        calls["n"] += 1
        if calls["n"] == 2:
            raise RuntimeError("crash while opening")
        return real_open(blob_id, index, blob)

    monkeypatch.setattr(blob_codec, "open_chunk", failing_open)
    out = tmp_path / "restored" / "out.bin"
    with pytest.raises(RuntimeError):
        blob_codec.open_file(dest, out, blob_id="crash-open")
    assert not out.exists()
    assert list(out.parent.iterdir()) == []


def test_cleanup_stale_parts_removes_only_old_temp_files(tmp_path):
    cold = tmp_path / "cold"
    cold.mkdir()
    old_part = cold / ".x.part"
    old_tmp = cold / "y.tmp"
    fresh = cold / "z.part"
    keep = cold / "keep.blob"
    for path in (old_part, old_tmp, fresh, keep):
        path.write_bytes(b"data")
    old = time.time() - 3600
    for path in (old_part, old_tmp, keep):
        os.utime(path, (old, old))
    link = cold / "link.part"
    try:
        link.symlink_to(keep)
    except OSError:
        link = None

    assert cleanup_stale_parts(cold, older_than=60) == 2
    assert not old_part.exists() and not old_tmp.exists()
    assert fresh.exists() and keep.exists()
    if link is not None:
        assert link.is_symlink()
    assert cleanup_stale_parts(cold) == 1  # остаток fresh.part
    assert keep.exists()


# -- uploads + attachments (opt-in холодная копия) ---------------------------


def test_upload_route_keeps_live_plaintext_and_encrypts_cold_copy(tmp_path, store_codec):
    cold = ColdBlobStore(
        tmp_path / "cold", store_codec, store_type=StoreType.UPLOADS, chunk_size=64
    )
    limits = UploadsPolicy(max_file_mb=1, max_files=3, quota_mb=2)
    workspaces = {}

    async def space(request: Request):
        user = request.headers.get("x-user")
        if user != "alice":
            raise HTTPException(status_code=401)
        workspace = tmp_path / "ws"
        workspace.mkdir(exist_ok=True)
        workspaces["alice"] = workspace
        return SimpleNamespace(workspace_path=workspace)

    api = APIRouter()
    register_upload_routes(api, space, lambda: limits, cold_store=cold)
    app = FastAPI()
    app.include_router(api)
    client = TestClient(app, headers={"x-user": "alice"})

    payload = b"secret-upload-bytes " * 20
    response = client.post(
        "/api/workspace/uploads",
        files={"files": ("secret.txt", payload, "text/plain")},
    )
    assert response.status_code == 200, response.text
    item = response.json()["files"][0]

    # Живой workspace и скачивание — plaintext, совместимо с агентами.
    assert item["path"] == "uploads/secret.txt"
    assert (workspaces["alice"] / item["path"]).read_bytes() == payload
    download = client.get(item["url"])
    assert download.status_code == 200 and download.content == payload

    # Холодная копия вне workspace — только шифртекст.
    assert item["cold_blob"] == "workspace-upload/uploads/secret.txt"
    cold_path = cold.path_for(item["cold_blob"])
    raw = cold_path.read_bytes()
    assert payload not in raw and b"secret-upload-bytes" not in raw
    assert cold.get_bytes(item["cold_blob"]) == payload
    assert list((tmp_path / "cold").glob("*.part")) == []


def test_save_images_writes_live_file_and_encrypted_cold_copy_without_data_url_duplicate(
    tmp_path, store_codec
):
    image = Image.new("RGB", (8, 8), "red")
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    raw_png = buffer.getvalue()
    attachment = ImageAttachment(
        jpeg="data:image/jpeg;base64," + base64.b64encode(b"normalized-jpeg").decode(),
        data=raw_png,
        mime="image/png",
        suffix=".png",
    )
    cold = ColdBlobStore(
        tmp_path / "cold", store_codec, store_type=StoreType.UPLOADS, chunk_size=64
    )
    saved = save_images([attachment], tmp_path / "ws", context="chat-1", cold_store=cold)
    entry = saved[0]
    assert (tmp_path / "ws" / entry["path"]).read_bytes() == raw_png
    assert entry["cold_blob"] == f"attachment/chat-1/{entry['name']}"

    cold_raw = cold.path_for(entry["cold_blob"]).read_bytes()
    assert raw_png not in cold_raw
    assert base64.b64encode(raw_png) not in cold_raw
    assert b"data:image" not in cold_raw
    assert cold.get_bytes(entry["cold_blob"]) == raw_png
    # В холодном каталоге только один ciphertext-файл, никаких plaintext дублей.
    files = list((tmp_path / "cold").iterdir())
    assert len(files) == 1 and files[0].suffix == ".blob"


# -- chunked uploads (opt-in защищённая сессия) ------------------------------


def test_chunked_upload_protected_roundtrip_and_leftovers_cleaned(tmp_path, blob_codec):
    clock = [1_700_000_000.0]
    limits = UploadsPolicy(
        max_file_mb=64, max_files=3, quota_mb=8, chunk_size_mb=1, session_ttl_hours=48
    )
    store = UploadSessionStore(lambda: limits, clock=lambda: clock[0], blob_codec=blob_codec)
    root = tmp_path / "ws"
    root.mkdir()
    target = target_for_root(root)

    data = b"A" * MB + b"B" * 123
    session, created = store.open_session(
        target, filename="big.bin", size=len(data), fingerprint="fp-protected"
    )
    assert created
    sessions_dir = root / SESSIONS_DIR
    part = sessions_dir / f"{session['session_id']}.part"
    assert part.exists() and part.stat().st_size == 0

    store.write_chunk(target, session["session_id"], 1, data[MB:])
    store.write_chunk(target, session["session_id"], 0, data[:MB])

    chunk_files = sorted(sessions_dir.glob(f"{session['session_id']}.*{CHUNK_SUFFIX}"))
    assert len(chunk_files) == 2
    for chunk_file in chunk_files:
        raw = chunk_file.read_bytes()
        assert b"A" * 16 not in raw and b"B" * 16 not in raw

    saved = store.complete(target, session["session_id"])
    assert saved["path"] == "uploads/big.bin"
    assert (root / "uploads" / "big.bin").read_bytes() == data

    leftovers = [
        path.name
        for path in sessions_dir.iterdir()
        if path.name.startswith(session["session_id"]) or path.name.endswith((".part", ".tmp"))
    ]
    assert leftovers == []


def test_chunked_upload_protected_tamper_and_crash_cleanup(tmp_path, blob_codec, monkeypatch):
    clock = [1_700_000_000.0]
    limits = UploadsPolicy(
        max_file_mb=64, max_files=3, quota_mb=8, chunk_size_mb=1, session_ttl_hours=48
    )
    store = UploadSessionStore(lambda: limits, clock=lambda: clock[0], blob_codec=blob_codec)
    root = tmp_path / "ws"
    root.mkdir()
    target = target_for_root(root)
    sessions_dir = root / SESSIONS_DIR

    data = b"X" * MB + b"Y" * 10
    session, _ = store.open_session(
        target, filename="tampered.bin", size=len(data), fingerprint="fp-tamper"
    )
    sid = session["session_id"]
    store.write_chunk(target, sid, 0, data[:MB])
    store.write_chunk(target, sid, 1, data[MB:])

    # Меняем chunk 0 и chunk 1 местами на диске: AAD-привязка индекса ломается.
    p0 = sessions_dir / f"{sid}.0{CHUNK_SUFFIX}"
    p1 = sessions_dir / f"{sid}.1{CHUNK_SUFFIX}"
    b0, b1 = p0.read_bytes(), p1.read_bytes()
    p0.write_bytes(b1)
    p1.write_bytes(b0)
    with pytest.raises(Exception) as excinfo:
        store.complete(target, sid)
    assert "integrity" in str(excinfo.value) or "failed" in str(excinfo.value)
    assert not (root / "uploads" / "tampered.bin").exists()
    assert list(sessions_dir.glob("*.tmp")) == []

    # Возвращаем chunk'и и роняем расшифровку на втором chunk: цель не появляется.
    p0.write_bytes(b0)
    p1.write_bytes(b1)
    real_open = blob_codec.open_chunk
    calls = {"n": 0}

    def failing_open(blob_id, index, blob):
        calls["n"] += 1
        if calls["n"] == 2:
            raise RuntimeError("crash during decrypt")
        return real_open(blob_id, index, blob)

    monkeypatch.setattr(blob_codec, "open_chunk", failing_open)
    with pytest.raises(Exception):
        store.complete(target, sid)
    assert not (root / "uploads" / "tampered.bin").exists()
    assert list(sessions_dir.glob("*.tmp")) == []
    monkeypatch.setattr(blob_codec, "open_chunk", real_open)

    # Осиротевшие .tmp/.chunk убираются gc после TTL.
    orphan_chunk = sessions_dir / f"{'a' * 32}.0{CHUNK_SUFFIX}"
    orphan_chunk.write_bytes(b"orphan")
    orphan_tmp = sessions_dir / ".orphan.tmp"
    orphan_tmp.write_bytes(b"tmp")
    old = clock[0] - 48 * 3600 - 10
    os.utime(orphan_chunk, (old, old))
    os.utime(orphan_tmp, (old, old))
    assert store.gc(now=clock[0] + 1) >= 1
    assert not orphan_chunk.exists() and not orphan_tmp.exists()


# -- checkpoints: opt-in зашифрованная архивная копия ------------------------


def test_checkpoint_export_archive_encrypted_and_restores(tmp_path, store_codec):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "notes.md").write_text("secret notes v1")
    (workspace / "sub").mkdir()
    (workspace / "sub" / "a.txt").write_text("alpha-secret")

    checkpoints = Checkpoints(tmp_path / "store")
    before = checkpoints.snapshot(workspace)
    codec = ChunkedBlobCodec(store_codec, store_type=StoreType.CHECKPOINTS, chunk_size=32)
    destination = tmp_path / "cold" / "checkpoint.blob"
    summary = checkpoints.export_archive(workspace, destination, codec=codec)

    raw = destination.read_bytes()
    assert b"secret notes" not in raw and b"alpha-secret" not in raw
    assert list(destination.parent.glob("*.tmp")) == []

    restored_dir = tmp_path / "restored"
    restored = checkpoints.open_archive(
        destination, restored_dir, codec=codec, blob_id=summary["blob_id"]
    )
    assert sorted(restored) == ["notes.md", "sub/a.txt"]
    assert (restored_dir / "notes.md").read_text() == "secret notes v1"
    assert (restored_dir / "sub" / "a.txt").read_text() == "alpha-secret"

    tampered = tmp_path / "tampered.blob"
    bad = bytearray(raw)
    bad[-1] ^= 0x01
    tampered.write_bytes(bytes(bad))
    with pytest.raises(Exception):
        checkpoints.open_archive(
            tampered, tmp_path / "restored2", codec=codec, blob_id=summary["blob_id"]
        )
    with pytest.raises(Exception):
        checkpoints.open_archive(
            destination, tmp_path / "restored3", codec=codec, blob_id="wrong-blob-id"
        )

    # Штатный snapshot/restore не затронут шифрованием.
    (workspace / "notes.md").write_text("changed")
    checkpoints.restore(workspace, before)
    assert (workspace / "notes.md").read_text() == "secret notes v1"
