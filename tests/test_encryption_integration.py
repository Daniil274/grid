"""End-to-end protected (GRC2) user space: real composition, not env flags.

Проверяем настоящий ``UserSpace`` в protected-режиме: чат и производные
(каталог, trace-шаги, память, сессии агента, поисковый индекс) пишутся через
фактический runtime path, читаются обратно, а контрольный plaintext
отсутствует во всех файлах пространства, включая SQLite WAL/SHM.

Также проверяем оба источника ROOT (single-user ``secrets.key`` и multi-user
``GRID_SECRETS_KEY``), fail-closed при отсутствии/неверном ROOT, изоляцию
protected-поиска и protected-публикации (public + owner) через сервер.
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
import stat
from pathlib import Path

import pytest
from cryptography.fernet import Fernet

from core.crypto import CryptoError
from core.memory import MemoryRecord
from tests.test_web_space import MINIMAL_CONFIG
from web_chat.deployment import Deployment
from web_chat.encryption import EncryptionUnavailable
from web_chat.identity import User
from web_chat.space import SpaceLayout, UserSpace
from web_chat.spaces import SpacePool
from web_chat.server import WebChatServer
from web_chat.trace import LAZY_FIELD_BYTES
from web_chat.vault import local_vault

CHAT_SECRET = "chatplaintextalpha9f3a1"
TITLE_SECRET = "titleplaintextbeta7c2d"
MEMORY_SECRET = "memoryplaintextgamma4e5f"
MEMORY_TITLE = "memorytitledelta1122"
MEMORY_KEY = "memorykeyepsilon3344"
SESSION_SECRET = "sessionplaintextzeta5566"
TRACE_SECRET = "traceplaintexteta7788"
SHARE_BODY_SECRET = "shareplaintextbody9988"
SHARE_TITLE_SECRET = "shareplaintexttitle7766"

MARKERS = [
    CHAT_SECRET,
    TITLE_SECRET,
    MEMORY_SECRET,
    MEMORY_TITLE,
    MEMORY_KEY,
    SESSION_SECRET,
    TRACE_SECRET,
]


def _key() -> str:
    return Fernet.generate_key().decode()


def _deployment(tmp_path: Path) -> Deployment:
    config_file = tmp_path / "config.yaml"
    config_file.write_text(MINIMAL_CONFIG, encoding="utf-8")
    return Deployment(config_path=str(config_file), routing_path=None)


def _protected_env(monkeypatch: pytest.MonkeyPatch, key: str | None = None) -> str:
    chosen = key or _key()
    monkeypatch.setenv("TEST_OPENROUTER_KEY", "test-key")
    monkeypatch.setenv("GRID_ENCRYPTION_MODE", "protected")
    monkeypatch.setenv("GRID_ENCRYPTION_REQUIRED", "1")
    monkeypatch.setenv("GRID_SECRETS_KEY", chosen)
    monkeypatch.delenv("GRID_ENCRYPTION_LEGACY_READ", raising=False)
    monkeypatch.delenv("GRID_ENCRYPTION_KEYRING", raising=False)
    return chosen


def _scan_plaintext(root: Path, markers: list[str]) -> dict[str, str]:
    hits: dict[str, str] = {}
    if not root.exists():
        return hits
    for path in sorted(root.rglob("*")):
        if not path.is_file():
            continue
        data = path.read_bytes()
        for marker in markers:
            if marker.encode("utf-8") in data:
                hits[str(path.relative_to(root))] = marker
    return hits


def _write_chat(space: UserSpace, *, text: str, title: str) -> str:
    manager = space.context_manager()
    context_id = manager.start_new_context()
    manager.append_message_to(context_id, "user", text)
    manager.update_context_metadata(context_id, {"title": title})
    manager.save(strict=True)
    return context_id


def test_protected_space_writes_chat_and_derived_stores_without_plaintext(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _protected_env(monkeypatch)
    deployment = _deployment(tmp_path)
    root = tmp_path / "users" / "u1"

    space = UserSpace(deployment, user_id="u1", layout=SpaceLayout.under(root))
    try:
        assert space.encryption is not None
        assert space.encryption.settings.protected is True
        assert space.encryption.settings.required is True

        # -- чат -----------------------------------------------------------
        context_id = _write_chat(space, text=CHAT_SECRET, title=TITLE_SECRET)
        manager = space.context_manager()
        view = manager.conversation_view(context_id)
        assert view["messages"][0].content == CHAT_SECRET
        assert view["metadata"]["title"] == TITLE_SECRET

        conversation_file = root / "conversations" / f"{context_id}.grc"
        assert conversation_file.read_bytes()[:4] == b"GRC2"
    finally:
        asyncio.run(space.close())

    # Перезапуск пространства: каталог индексирует чат из GRC2-файла.
    space = UserSpace(deployment, user_id="u1", layout=SpaceLayout.under(root))
    try:
        assert space.encryption is not None
        assert space.search is not None
        assert space.search.protected is not None
        manager = space.context_manager()
        assert manager.conversation_view(context_id)["messages"][0].content == CHAT_SECRET

        # -- каталог -------------------------------------------------------
        catalog_file = root / "chat_index.sqlite"
        assert catalog_file.is_file()
        connection = sqlite3.connect(catalog_file)
        try:
            row = connection.execute(
                "SELECT metadata, first_user FROM chats WHERE context_id = ?",
                (context_id,),
            ).fetchone()
        finally:
            connection.close()
        assert row is not None
        assert row[0].startswith("g2:") and row[1].startswith("g2:")
        assert manager._catalog is not None
        assert manager._catalog.rows()[context_id]["metadata"]["title"] == TITLE_SECRET

        # -- trace-шаги ----------------------------------------------------
        step = {
            "id": "s1",
            "kind": "tool",
            "title": "read",
            "status": "done",
            "body": TRACE_SECRET + "x" * (LAZY_FIELD_BYTES * 2),
        }
        light = space.trace_store.put_steps(context_id, "msg-1", [step])
        assert light[0]["lazy"] is True
        stored = space.trace_store.get_step(context_id, "msg-1", "s1")
        assert stored is not None and stored["body"].startswith(TRACE_SECRET)
        trace_file = root / "trace_steps.sqlite"
        connection = sqlite3.connect(trace_file)
        try:
            blob = connection.execute("SELECT payload FROM step_payloads").fetchone()[0]
        finally:
            connection.close()
        assert bytes(blob)[:4] == b"GRC2"

        # -- память агента -------------------------------------------------
        factory = space.factory
        memory = factory.get_workspace_memory_manager()
        record = memory.remember(
            MemoryRecord(MEMORY_SECRET, key=MEMORY_KEY, title=MEMORY_TITLE)
        )
        loaded = memory.get(record.id)
        assert loaded is not None
        assert loaded.content == MEMORY_SECRET
        assert loaded.title == MEMORY_TITLE
        assert [hit.record.id for hit in memory.search(MEMORY_SECRET)] == [record.id]
        assert (root / "memory.sqlite").is_file()

        # -- сессия агента -------------------------------------------------
        session = factory._create_persistent_sqlite_session(f"agent_writer_{context_id}")
        try:
            items = [{"role": "user", "content": SESSION_SECRET}]
            asyncio.run(session.add_items(items))
            assert asyncio.run(session.get_items()) == items
        finally:
            session.close()
        session_db = root / "agent_sessions.db"
        connection = sqlite3.connect(session_db)
        try:
            rows = connection.execute("SELECT message_data FROM agent_messages").fetchall()
        finally:
            connection.close()
        assert rows and all(str(text).startswith("g2:") for (text,) in rows)

        # -- поисковый индекс ---------------------------------------------
        assert space.search.indexer.wait_idle(10.0)
        found = asyncio.run(space.search.search(CHAT_SECRET))
        assert found["protected"] is True
        assert found["degraded"] is False
        assert [item["context_id"] for item in found["results"]] == [context_id]
        # Protected-профиль не обещает hybrid/semantic: явная деградация до exact lexical.
        hybrid = asyncio.run(space.search.search(CHAT_SECRET, mode="hybrid"))
        assert hybrid["mode"] == "lexical"
        assert hybrid["degraded_reason"] == "protected_exact_only"
        assert (root / "search.sqlite").is_file()

        # -- контрольный plaintext не должен встречаться ни в одном файле ---
        assert (root / "keys.sqlite").is_file()
        assert _scan_plaintext(root, MARKERS) == {}
    finally:
        asyncio.run(space.close())


def test_single_user_secrets_key_protects_space_without_env_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TEST_OPENROUTER_KEY", "test-key")
    monkeypatch.setenv("GRID_ENCRYPTION_MODE", "protected")
    monkeypatch.setenv("GRID_ENCRYPTION_REQUIRED", "1")
    monkeypatch.delenv("GRID_SECRETS_KEY", raising=False)
    monkeypatch.delenv("GRID_ENCRYPTION_LEGACY_READ", raising=False)
    monkeypatch.delenv("GRID_ENCRYPTION_KEYRING", raising=False)

    workdir = tmp_path / "workspace" / "user_test"
    logs_dir = workdir / "logs"
    logs_dir.mkdir(parents=True)
    # Как в config.yaml.example: logs_directory указывает на логи рабочей папки,
    # поэтому local_vault(records) и корень пространства — один каталог.
    config_text = MINIMAL_CONFIG.replace(
        "  working_directory: .\n",
        f"  working_directory: .\n  logs_directory: \"{logs_dir}\"\n",
    )
    config_file = tmp_path / "config.yaml"
    config_file.write_text(config_text, encoding="utf-8")
    deployment = Deployment(config_path=str(config_file), working_directory=str(workdir))
    records = Path(deployment.config.get_logs_directory())
    assert records.resolve() == logs_dir.resolve()

    local_vault(records)
    secrets_key = records / "secrets.key"
    assert secrets_key.is_file()
    assert stat.S_IMODE(secrets_key.stat().st_mode) == 0o600

    space = UserSpace(deployment, user_id="test")
    try:
        assert space.encryption is not None
        context_id = _write_chat(space, text=CHAT_SECRET, title=TITLE_SECRET)
        view = space.context_manager().conversation_view(context_id)
        assert view["messages"][0].content == CHAT_SECRET

        conversation_files = list((logs_dir / "context").glob("*.grc"))
        assert conversation_files
        assert all(path.read_bytes()[:4] == b"GRC2" for path in conversation_files)
        assert _scan_plaintext(logs_dir, [CHAT_SECRET, TITLE_SECRET]) == {}
    finally:
        asyncio.run(space.close())

    # Без ROOT (secrets.key удалён) protected-режим обязан отказать fail-closed.
    secrets_key.unlink()
    with pytest.raises(EncryptionUnavailable, match="root key"):
        UserSpace(deployment, user_id="test")


def test_missing_wrong_or_inconsistent_root_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    deployment = _deployment(tmp_path)

    # Нет ни GRID_SECRETS_KEY, ни secrets.key.
    monkeypatch.setenv("TEST_OPENROUTER_KEY", "test-key")
    monkeypatch.setenv("GRID_ENCRYPTION_MODE", "protected")
    monkeypatch.setenv("GRID_ENCRYPTION_REQUIRED", "1")
    monkeypatch.delenv("GRID_SECRETS_KEY", raising=False)
    monkeypatch.delenv("GRID_ENCRYPTION_LEGACY_READ", raising=False)
    missing_root = tmp_path / "users" / "missing"
    with pytest.raises(EncryptionUnavailable, match="root key"):
        UserSpace(deployment, user_id="missing", layout=SpaceLayout.under(missing_root))
    assert not list(missing_root.rglob("*.grc"))

    # REQUIRED=1 без MODE=protected — несовместимые флаги.
    monkeypatch.setenv("GRID_ENCRYPTION_MODE", "legacy")
    monkeypatch.setenv("GRID_SECRETS_KEY", _key())
    inconsistent = tmp_path / "users" / "inconsistent"
    with pytest.raises(EncryptionUnavailable, match="requires"):
        UserSpace(deployment, user_id="inconsistent", layout=SpaceLayout.under(inconsistent))

    # Верный ROOT пишет, чужой ROOT не читает (fail-closed, не plaintext).
    key_a = _protected_env(monkeypatch)
    root = tmp_path / "users" / "u1"
    layout = SpaceLayout.under(root)
    space = UserSpace(deployment, user_id="u1", layout=layout)
    try:
        context_id = _write_chat(space, text=CHAT_SECRET, title=TITLE_SECRET)
    finally:
        asyncio.run(space.close())

    key_b = _protected_env(monkeypatch)
    assert key_b != key_a
    with pytest.raises(CryptoError):
        wrong = UserSpace(deployment, user_id="u1", layout=layout)
        try:
            wrong.context_manager().conversation_view(context_id)
        finally:
            asyncio.run(wrong.close())


def test_protected_search_keeps_spaces_isolated(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _protected_env(monkeypatch)
    deployment = _deployment(tmp_path)
    alice = UserSpace(
        deployment, user_id="alice", layout=SpaceLayout.under(tmp_path / "users" / "alice")
    )
    bob = UserSpace(
        deployment, user_id="bob", layout=SpaceLayout.under(tmp_path / "users" / "bob")
    )
    try:
        alice_chat = _write_chat(alice, text=CHAT_SECRET, title=TITLE_SECRET)
        bob_chat = _write_chat(bob, text=MEMORY_SECRET, title=MEMORY_TITLE)
        assert alice.search is not None and bob.search is not None
        assert alice.search.indexer.wait_idle(10.0)
        assert bob.search.indexer.wait_idle(10.0)

        alice_hits = asyncio.run(alice.search.search(CHAT_SECRET))
        assert [item["context_id"] for item in alice_hits["results"]] == [alice_chat]
        # Чужой чат не находится даже по его точному секрету.
        assert asyncio.run(alice.search.search(MEMORY_SECRET))["results"] == []

        bob_hits = asyncio.run(bob.search.search(MEMORY_SECRET))
        assert [item["context_id"] for item in bob_hits["results"]] == [bob_chat]
        assert asyncio.run(bob.search.search(CHAT_SECRET))["results"] == []
    finally:
        asyncio.run(alice.close())
        asyncio.run(bob.close())


def test_server_protected_share_public_and_owner_flows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _protected_env(monkeypatch)
    deployment = _deployment(tmp_path)
    built: dict[str, UserSpace] = {}

    def build(user_id: str) -> UserSpace:
        if user_id not in built:
            built[user_id] = UserSpace(
                deployment,
                user_id=user_id,
                layout=SpaceLayout.under(tmp_path / "users" / user_id),
            )
        return built[user_id]

    async def identify(connection):
        return User(id="alice", username="alice", role="user")

    shares_dir = tmp_path / "shares"
    server = WebChatServer(
        deployment,
        SpacePool(build),
        identify=identify,
        warm_user=None,
        trusted_hosts=("testserver",),
        shares_dir=shares_dir,
    )
    try:
        assert server.shares is not None and server.shares._protected is True
        assert (
            server.project_share_store is not None
            and server.project_share_store._protected is True
        )
        space = build("alice")
        context_id = _write_chat(space, text=SHARE_BODY_SECRET, title=SHARE_TITLE_SECRET)
        document = {
            "version": 2,
            "title": SHARE_TITLE_SECRET,
            "created_at": "2026-01-01T00:00:00+00:00",
            "updated_at": "2026-01-01T00:00:00+00:00",
            "message_count": 1,
            "messages": [
                {
                    "id": "m1",
                    "role": "user",
                    "content": SHARE_BODY_SECRET,
                    "timestamp": "2026-01-01T00:00:00+00:00",
                }
            ],
        }
        share = server.shares.publish("alice", context_id, document)

        # Public flow: ссылка открывает документ; owner flow: find/state/revoke.
        public = server.shares.get(share.token)
        assert public is not None and public.document["messages"][0]["content"] == SHARE_BODY_SECRET
        found = server.shares.find("alice", context_id)
        assert found is not None and found.token == share.token
        assert server.shares.state("alice", context_id)["shared"] is True
        assert server.shares.revoke("alice", context_id) is True
        assert server.shares.get(share.token) is None

        project_share = server.project_share_store.publish_or_update(
            "alice", "prj-1", title=SHARE_TITLE_SECRET
        )
        assert server.project_share_store.state_for_project("alice", "prj-1")["shared"] is True
        assert server.project_share_store.get(project_share.token).title == SHARE_TITLE_SECRET
        assert server.project_share_store.revoke_project("alice", "prj-1") is True
        assert server.project_share_store.get(project_share.token) is None

        # Владельческий индекс и публичные файлы не содержат plaintext.
        index_files = list((shares_dir / "_index").glob("*.g2"))
        assert index_files
        assert all(path.read_text(encoding="utf-8").startswith("g2:") for path in index_files)
        assert _scan_plaintext(shares_dir, [SHARE_BODY_SECRET, SHARE_TITLE_SECRET]) == {}
    finally:
        for space in built.values():
            asyncio.run(space.close())


@pytest.mark.parametrize("single_user", [False, True])
def test_userspace_reads_sealed_grc1_during_explicit_legacy_window(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, single_user: bool
) -> None:
    """legacy_read использует исходный secret material из env или secrets.key."""
    from core.conversation_store import ConversationCodec, pack
    from core.crypto.keyprovider import FileKeyProvider

    root = tmp_path / "users" / ("single" if single_user else "multi")
    root.mkdir(parents=True)
    if single_user:
        _protected_env(monkeypatch)
        monkeypatch.delenv("GRID_SECRETS_KEY", raising=False)
        provider = FileKeyProvider(root / "secrets.key", create=True)
        legacy_codec = ConversationCodec.from_secrets((root / "secrets.key").read_text())
    else:
        key = _protected_env(monkeypatch)
        legacy_codec = ConversationCodec.from_secrets(key)
    monkeypatch.setenv("GRID_ENCRYPTION_LEGACY_READ", "1")

    context_id = "legacy-sealed-userspace"
    conversations = root / "conversations"
    conversations.mkdir()
    document = {
        "metadata": {"title": TITLE_SECRET},
        "conversation_history": [
            {"role": "user", "content": CHAT_SECRET, "timestamp": "2026-01-01T00:00:00"}
        ],
    }
    (conversations / f"{context_id}.grc").write_bytes(
        pack(json.dumps(document), context_id, legacy_codec)
    )
    (conversations / "manifest.json").write_text(
        json.dumps({"version": 1, "active_context_id": None}), encoding="utf-8"
    )

    space = UserSpace(
        _deployment(tmp_path), user_id="u1", layout=SpaceLayout.under(root)
    )
    try:
        view = space.context_manager().conversation_view(context_id)
        assert view["messages"][0].content == CHAT_SECRET
        assert view["metadata"]["title"] == TITLE_SECRET
    finally:
        asyncio.run(space.close())


def test_required_guard_and_crash_safe_single_file_move(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Required запрещает pending plaintext; окно миграции не оставляет хвостов."""
    _protected_env(monkeypatch)
    root = tmp_path / "users" / "single-file"
    root.mkdir(parents=True)
    context_id = "legacy-single-file"
    legacy_file = root / "conversations.json"
    legacy_file.write_text(
        json.dumps({
            "active_context_id": context_id,
            "contexts": {
                context_id: {
                    "conversation_history": [
                        {"role": "user", "content": CHAT_SECRET, "timestamp": "2026-01-01T00:00:00"}
                    ],
                    "execution_history": [],
                    "metadata": {"title": TITLE_SECRET},
                    "created_at": "2026-01-01T00:00:00",
                    "updated_at": "2026-01-01T00:00:00",
                }
            },
        }),
        encoding="utf-8",
    )
    before = legacy_file.read_bytes()
    deployment = _deployment(tmp_path)
    with pytest.raises(EncryptionUnavailable, match="legacy"):
        UserSpace(deployment, user_id="u1", layout=SpaceLayout.under(root))
    assert legacy_file.read_bytes() == before

    monkeypatch.setenv("GRID_ENCRYPTION_LEGACY_READ", "1")
    space = UserSpace(deployment, user_id="u1", layout=SpaceLayout.under(root))
    try:
        view = space.context_manager().conversation_view(context_id)
        assert view["messages"][0].content == CHAT_SECRET
        assert (root / "conversations" / f"{context_id}.grc").read_bytes()[:4] == b"GRC2"
        assert not list(root.glob("conversations.json*"))
        assert _scan_plaintext(root, [CHAT_SECRET, TITLE_SECRET]) == {}
    finally:
        asyncio.run(space.close())


def test_global_tracing_required_guard_does_not_open_plaintext_timeline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Второй tracing entrypoint не обходит required-guard AgentFactory."""
    import core.tracing.config as tracing_config_module

    _protected_env(monkeypatch)
    monkeypatch.setenv("GRID_TRACING_TYPE", "console")
    monkeypatch.setenv("GRID_TIMELINE_ENABLED", "true")
    monkeypatch.delenv("GRID_ENCRYPTION_ALLOW_PLAINTEXT_TIMELINE", raising=False)
    config = tracing_config_module.tracing_config
    monkeypatch.setattr(config, "_processors", [])
    monkeypatch.setattr(config, "_configured", True)
    monkeypatch.setattr(config, "apply", lambda: None)

    def forbidden_tracer():
        raise AssertionError("plaintext timeline must not be opened")

    monkeypatch.setattr("core.tracing.tracer.get_tracer", forbidden_tracer)
    tracing_config_module.configure_tracing_from_env()
    assert config._processors == []
