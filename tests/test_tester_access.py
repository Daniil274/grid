"""Tester — тип аккаунта без админки, 4 служебных назначения, сброс пароля."""

from __future__ import annotations

import asyncio
import sqlite3

import pytest
from fastapi.testclient import TestClient

from tests.test_web_spaces import FakeSpace
from web_chat.accounts import passwords
from web_chat.accounts.service import (
    PASSWORD_RESET_TTL,
    AccountError,
    Accounts,
)
from web_chat.accounts.services import SERVICE_LABELS, SERVICES
from web_chat.accounts.store import AccountStore
from web_chat.accounts.http import SessionAuth
from web_chat.entitlements import Plans, UserCredentials
from web_chat.identity import User
from web_chat.server import WebChatServer
from web_chat.spaces import SpacePool
from web_chat.vault import Cipher, Vault

PASSWORD = "correct horse battery"
SAME_SITE = {"Origin": "http://testserver"}


@pytest.fixture(autouse=True)
def cheap_hashing(monkeypatch):
    monkeypatch.setattr(passwords, "LOG2_N", 10)


class Clock:
    def __init__(self, now: float = 2_000_000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def accounts(tmp_path, clock):
    store = AccountStore(tmp_path / "accounts.db")
    yield Accounts(store, clock=clock)
    store.close()


# -- миграция и хранение --------------------------------------------------------

def test_migration_v7_adds_account_type_without_rebuilding_role_check(tmp_path):
    from web_chat.accounts.store import MIGRATIONS

    path = tmp_path / "old.db"
    old = sqlite3.connect(path)
    for number, script in enumerate(MIGRATIONS[:7], start=1):
        for statement in filter(str.strip, script.split(";")):
            old.execute(statement)
    old.execute("PRAGMA user_version = 7")
    old.execute("INSERT INTO users (id, username, password_hash, role, created_at) VALUES ('u1','old','h','user',1.0)")
    old.commit()
    old.close()

    store = AccountStore(path)
    record = store.user_by_id("u1")
    assert record.user.username == "old"
    assert record.user.role == "user"
    assert record.user.account_type == ""
    assert record.user.services == ()
    assert record.account_type == ""
    # role-check остался прежним: tester хранится в отдельном поле.
    with sqlite3.connect(path) as db:
        version = db.execute("PRAGMA user_version").fetchone()[0]
        sql = db.execute("SELECT sql FROM sqlite_master WHERE name='users'").fetchone()[0]
    assert version == len(MIGRATIONS)
    assert "CHECK (role IN ('admin', 'user'))" in sql
    assert "account_type" in sql and "service_grants" in sql
    store.close()


def test_tester_is_user_with_separate_type_and_services(accounts):
    admin = accounts.create_user("root", PASSWORD, role="admin")
    code, invite = accounts.create_invite(
        admin, account_type="tester", services=["embeddings", "policy", "STT", "tts"],
    )
    assert invite.account_type == "tester"
    assert invite.role == "user"
    assert set(invite.services) == {"embeddings", "policy_decisions", "stt", "tts"}

    tester = accounts.register(code, "tester1", PASSWORD)
    assert tester.role == "user" and tester.account_type == "tester"
    assert tester.is_tester and not tester.is_admin
    assert set(accounts.services_of(tester.id)) == {"embeddings", "policy_decisions", "stt", "tts"}
    listed = next(a.to_dict() for a in accounts.accounts() if a.user.id == tester.id)
    assert listed["account_type"] == "tester" and "embeddings" in listed["services"]
    with pytest.raises(AccountError):
        accounts.request_password_reset(tester, tester.id)  # не админ


def test_services_are_refused_for_non_tester_invites(accounts):
    for role, atype in (("user", ""), ("admin", ""), ("admin", "tester")):
        with pytest.raises(AccountError):
            accounts.create_invite(None, role=role, account_type=atype, services=["embeddings"])
    with pytest.raises(AccountError):
        accounts.create_invite(None, account_type="tester", services=["router"])
    with pytest.raises(AccountError):
        accounts.create_user("bad", PASSWORD, account_type="tester", services=["embeddings"], role="admin")


def test_invite_with_services_survives_reopen(tmp_path):
    store = AccountStore(tmp_path / "a.db")
    accounts = Accounts(store)
    admin = accounts.create_user("root", PASSWORD, role="admin")
    code, invite = accounts.create_invite(admin, account_type="tester", services=["embeddings", "stt"])
    store.close()

    reopened = Accounts(AccountStore(tmp_path / "a.db"))
    listed = reopened.invites()[0]
    assert listed.id == invite.id
    assert listed.account_type == "tester"
    assert set(listed.services) == {"embeddings", "stt"}
    registered = reopened.register(code, "tester1", PASSWORD)
    assert set(registered.services) == {"embeddings", "stt"}
    assert reopened.service_usage(registered.id) == {}


# -- одноразовое восстановление пароля -----------------------------------------

def test_password_reset_is_one_time_30_days_revokes_sessions_and_has_no_plaintext(accounts, clock, tmp_path):
    admin = accounts.create_user("root", PASSWORD, role="admin")
    user = accounts.create_user("alice", PASSWORD)
    _, first = accounts.sign_in("alice", PASSWORD)
    _, second = accounts.sign_in("alice", PASSWORD)

    code, reset = accounts.request_password_reset(admin, user.id)
    assert reset.expires_at == pytest.approx(clock.now + PASSWORD_RESET_TTL)
    assert PASSWORD_RESET_TTL == 30 * 24 * 3600
    # В файле БД и WAL нет самого кода.
    db = tmp_path / "accounts.db"
    raw = b"".join(p.read_bytes() for p in [db, db.with_name(db.name + "-wal")] if p.exists())
    assert code.encode() not in raw

    # Досрочная ссылка не работает для другого пользователя/после истечения.
    clock.now += PASSWORD_RESET_TTL + 1
    with pytest.raises(AccountError, match="invalid or has expired"):
        accounts.reset_password(code, "a brand new password")
    accounts.reset_password(*(lambda: (accounts.request_password_reset(admin, user.id)[0], "a brand new password"))())

    # Все сессии отозваны, старый пароль не подходит, новый работает.
    assert accounts.user_for_session(first) is None
    assert accounts.user_for_session(second) is None
    with pytest.raises(AccountError):
        accounts.sign_in("alice", PASSWORD)
    assert accounts.sign_in("alice", "a brand new password")[0].id == user.id
    # Повторное использование кода запрещено.
    with pytest.raises(AccountError, match="invalid or has expired|already"):
        accounts.reset_password(code, "another long password")


def test_admin_only_issues_password_reset(accounts):
    admin = accounts.create_user("root", PASSWORD, role="admin")
    user = accounts.create_user("alice", PASSWORD)
    code, _ = accounts.request_password_reset(admin, user.id)
    with pytest.raises(AccountError):
        accounts.request_password_reset(user, admin.id)
    with pytest.raises(AccountError):
        accounts.request_password_reset(admin, user.id, ttl=31 * 24 * 3600)
    accounts.reset_password(code, "the new password 1")
    # Повторная выдача инвалидирует прежнюю неиспользованную ссылку.
    old, _ = accounts.request_password_reset(admin, user.id)
    new, _ = accounts.request_password_reset(admin, user.id)
    with pytest.raises(AccountError):
        accounts.reset_password(old, "the third password")
    accounts.reset_password(new, "the third password")


# -- служебные ресурсы оператора -------------------------------------------------

class Provider:
    def __init__(self, name, base_url, api_key_env):
        self.name = name
        self.base_url = base_url
        self.api_key_env = api_key_env
        self.auth = "api_key"


class Config:
    """Минимальный конфиг оператора для Plans/ServiceCredentials."""

    def __init__(self):
        self.tiers = {}
        self.pools = {}
        self.user_limits = object()
        self.default_tier = "default"
        self.providers = {
            "emb": Provider("emb", "https://emb.example/v1", "EMB_KEY"),
            "pol": Provider("pol", "https://pol.example/v1", "POL_KEY"),
            "voice": Provider("voice", "https://voice.example/v1", "VOICE_KEY"),
            "other": Provider("other", "https://other.example/v1", "OTHER_KEY"),
        }
        self.models = {}
        self.memory = type("Memory", (), {"embeddings": type("E", (), {"provider": "emb"})()})()
        self.voice = type("Voice", (), {
            "stt": type("Stt", (), {"provider": "voice"})(),
            "tts": type("Tts", (), {"provider": "voice"})(),
        })()
        self.settings = type("Settings", (), {
            "action_policy": type("Policy", (), {
                "mode": "on",
                "validator": type("V", (), {"routes": ["pol"]})(),
            })(),
        })()


def test_tester_entitlement_services_only_for_tester_and_service_key_scoped():
    config = Config()
    plans = Plans(lambda: config)
    env = {"EMB_KEY": "emb-secret", "POL_KEY": "pol-secret", "VOICE_KEY": "voice-secret", "OTHER_KEY": "other-secret"}
    tester_ent = plans.resolve(admin=False, role="user", account_type="tester", services=["embeddings", "stt"])
    assert tester_ent.services == frozenset({"embeddings", "stt"})
    user_ent = plans.resolve(admin=False, role="user", services=["embeddings"])
    assert user_ent.services == frozenset()

    creds = UserCredentials("u1", lambda: tester_ent, plans, None, environ=env)
    emb = creds.service_source("embeddings")
    assert emb is not None
    for provider in config.providers.values():
        if provider.name == "emb":
            assert emb.allows(provider)
            assert asyncio.run(emb.credential(provider)).source == "service:embeddings"
        else:
            assert not emb.allows(provider)
            with pytest.raises(Exception):
                asyncio.run(emb.credential(provider))
    assert creds.service_source("policy_decisions") is None
    # Обычный агентский доступ тестера не получает ключ оператора.
    assert not creds.available(config.providers["emb"])
    with pytest.raises(Exception):
        asyncio.run(creds.credential(config.providers["emb"]))
    # STT/TTS имеют общий разрешённый провайдер, другой ключ — нет.
    stt = creds.service_source("stt")
    assert stt is not None and stt.allows(config.providers["voice"])
    assert not stt.allows(config.providers["other"])


def test_voice_gating_allows_only_granted_tester_services():
    from web_chat.voice import VoiceForbiddenError, VoiceService

    tester = User(id="t", username="t", role="user", account_type="tester", services=("stt",))
    VoiceService._require_service(tester, "stt", "STT")
    with pytest.raises(VoiceForbiddenError):
        VoiceService._require_service(tester, "tts", "TTS")
    regular = User(id="r", username="r", role="user")
    VoiceService._require_service(regular, "stt", "STT")


# -- HTTP: инвайт, /me, сброс пароля, форма ---------------------------------------

class Deployment:
    pass


@pytest.fixture
def keyed(tmp_path):
    store = AccountStore(tmp_path / "web.db")
    vault = Vault(store, Cipher([Cipher.new_key()]))
    accounts = Accounts(store, vault=vault)
    accounts.create_user("root", PASSWORD, role="admin")
    accounts.create_user("alice", PASSWORD)
    server = WebChatServer(
        Deployment(), SpacePool(FakeSpace), auth=SessionAuth(accounts, tiers=Plans(lambda: Config()).tier_names),
        warm_user=None, trusted_hosts=("testserver",),
    )
    yield accounts, server, store
    store.close()


def signed_in(server, username, password=PASSWORD):
    client = TestClient(server.app, headers=SAME_SITE)
    response = client.post("/api/auth/login", json={"username": username, "password": password})
    assert response.status_code == 200, response.text
    return client


def test_admin_invite_tester_services_and_non_admin_refused(keyed):
    accounts, server, _ = keyed
    root = signed_in(server, "root")
    alice = signed_in(server, "alice")

    assert alice.post("/api/admin/invites", json={"account_type": "tester", "services": ["embeddings"]}).status_code == 403
    created = root.post("/api/admin/invites", json={
        "role": "user", "account_type": "tester", "services": ["embeddings", "policy_decisions", "stt", "tts"],
    })
    assert created.status_code == 201, created.text
    body = created.json()
    assert body["account_type"] == "tester" and set(body["services"]) == set(SERVICES)
    listed = root.get("/api/admin/invites").json()[0]
    assert listed["services"] == body["services"] and "code" not in listed
    services = root.get("/api/admin/services").json()["services"]
    assert {s["id"] for s in services} == set(SERVICES) and all(s["label"] == SERVICE_LABELS[s["id"]] for s in services)

    newcomer = TestClient(server.app, headers=SAME_SITE)
    joined = newcomer.post("/api/auth/register", json={"invite": body["code"], "username": "tester1", "password": PASSWORD})
    assert joined.status_code == 201
    me = newcomer.get("/api/auth/me").json()
    assert me["account_type"] == "tester" and me["is_tester"] and not me["is_admin"]
    assert me["services"] == body["services"]
    assert newcomer.get("/api/admin/users").status_code == 403


def test_admin_password_reset_http_and_one_time_change(keyed):
    accounts, server, _ = keyed
    root = signed_in(server, "root")
    alice_id = accounts.find_user("alice").id
    alice = signed_in(server, "alice")

    refused = signed_in(server, "alice").post(f"/api/admin/users/{alice_id}/password-reset")
    assert refused.status_code == 403
    created = root.post(f"/api/admin/users/{alice_id}/password-reset")
    assert created.status_code == 201, created.text
    body = created.json()
    assert body["code"] and body["link"] == f"/login#reset={body['code']}"
    page = TestClient(server.app, headers=SAME_SITE).get("/login").text
    assert 'id="reset-password"' in page

    newcomer = TestClient(server.app, headers=SAME_SITE)
    changed = newcomer.post("/api/auth/reset-password", json={"code": body["code"], "password": "a new long password"})
    assert changed.status_code == 200, changed.text
    assert alice.get("/api/auth/me").status_code == 401  # сессии отозваны
    assert newcomer.post("/api/auth/reset-password", json={"code": body["code"], "password": "another password 1"}).status_code == 400
    assert signed_in(server, "alice", "a new long password").get("/api/auth/me").status_code == 200


def test_invite_form_persists_without_tokens_in_local_storage(keyed):
    _, server, _ = keyed
    root = signed_in(server, "root")
    html = root.get("/").text
    assert 'name="account_type"' in html and 'value="tester"' in html
    for name in SERVICES:
        assert f'name="services" value="{name}"' in html
    script = root.get("/static/js/accounts/admin.js").text
    assert "sessionStorage" in script and "localStorage" in script
    assert "DRAFT_KEY" in script and "CREATED_KEY" in script
    # Одноразовые ссылки/коды никогда не пишутся в localStorage.
    assert "storageSet(localStorage" in script
    for line in script.splitlines():
        if "localStorage" in line and "storageSet" in line:
            assert "inviteDraft" in line or "DRAFT_KEY" in line or "draft" in line.lower()


# -- стыки запуска, spend и отказов ------------------------------------------------

def _configured_tiers_config():
    """Конфиг с явным тарифом, который даёт pool оператора обычным пользователям."""
    from types import SimpleNamespace

    config = Config()
    config.tiers = {
        "default": SimpleNamespace(
            label="Default",
            pool="default",
            own_credentials=["openai"],
            models=["*"],
            limits=config.user_limits,
        )
    }
    return config


def test_startup_entitlement_reads_account_type_services_and_no_operator_pool(tmp_path):
    from web_chat.__main__ import user_entitlement

    config = _configured_tiers_config()
    plans = Plans(lambda: config)
    store = AccountStore(tmp_path / "start.db")
    accounts = Accounts(store)
    try:
        admin = accounts.create_user("root", PASSWORD, role="admin")
        code, _ = accounts.create_invite(admin, account_type="tester", services=["embeddings"])
        tester = accounts.register(code, "tester1", PASSWORD)

        closure = user_entitlement(plans, accounts, tester.id)
        ent = closure()
        assert ent.is_tester and ent.account_type == "tester"
        assert ent.services == frozenset({"embeddings"})
        # Даже на тарифе с pool оператора tester агентских ключей не получает.
        assert ent.pool is None

        # Назначения читаются заново: смена в БД видна без пересборки space.
        store.set_services(tester.id, ("stt", "tts"))
        assert closure().services == frozenset({"stt", "tts"})
        # Обычный пользователь того же тарифа сохраняет pool.
        regular = accounts.create_user("alice", PASSWORD)
        assert user_entitlement(plans, accounts, regular.id)().pool == "default"
    finally:
        store.close()


def test_space_meter_counts_tester_service_calls_separately(tmp_path):
    from core.model_access import SpendEvent
    from core.pricing import COMPUTED, Cost, TokenUsage
    from web_chat.spend import SpaceMeter
    from web_chat.usage import UsageStore

    store = AccountStore(tmp_path / "meter.db")
    accounts = Accounts(store)
    try:
        admin = accounts.create_user("root", PASSWORD, role="admin")
        code, _ = accounts.create_invite(admin, account_type="tester", services=["embeddings"])
        tester = accounts.register(code, "tester1", PASSWORD)

        usage = UsageStore()
        usage.accounts = accounts
        meter = SpaceMeter(tester.id, usage)
        meter(SpendEvent("emb", "vector", TokenUsage(11, 0), Cost(70, COMPUTED),
                         "service:embeddings", True, False))
        meter(SpendEvent("p", "chat", TokenUsage(100, 20), Cost(500, COMPUTED),
                         "own", False, False))
        assert accounts.service_usage(tester.id) == {
            "embeddings": {"calls": 1, "tokens_in": 11, "tokens_out": 0}
        }
        meter(SpendEvent("emb", "vector", TokenUsage(7, 0), Cost(30, COMPUTED),
                         "service:embeddings", True, False))
        assert accounts.service_usage(tester.id)["embeddings"] == {
            "calls": 2, "tokens_in": 18, "tokens_out": 0
        }
        usage.close()
    finally:
        store.close()


def test_tester_without_embeddings_does_not_fall_back_to_operator_key(tmp_path):
    from types import SimpleNamespace

    from core.factory.memory import MemoryUpkeep

    config = Config()
    plans = Plans(lambda: config)
    ent = plans.resolve(admin=False, role="user", account_type="tester", services=[])
    creds = UserCredentials("t1", lambda: ent, plans, None, environ={"EMB_KEY": "secret"})

    def forbidden_make_client(*args, **kwargs):
        raise AssertionError("silent fallback to operator key must not happen")

    upkeep = object.__new__(MemoryUpkeep)
    upkeep.config = SimpleNamespace(
        get_memory_config=lambda: SimpleNamespace(
            embeddings=SimpleNamespace(provider="emb", model="vector", query_instruction=None, batch_size=8)
        ),
        get_provider=lambda key: config.providers["emb"],
    )
    upkeep.models = SimpleNamespace(
        access=SimpleNamespace(
            credentials=creds, _on_spend=None, _prices=None, _unknown_price=None,
        ),
        make_client=forbidden_make_client,
    )
    assert upkeep.memory_embedder() is None


def test_tester_password_reset_keeps_original_invite_services(keyed, clock):
    accounts, server, _ = keyed
    root = signed_in(server, "root")
    created = root.post("/api/admin/invites", json={
        "role": "user", "account_type": "tester", "services": ["embeddings", "stt"],
    })
    code = created.json()["code"]
    newcomer = TestClient(server.app, headers=SAME_SITE)
    joined = newcomer.post("/api/auth/register", json={
        "invite": code, "username": "tester1", "password": PASSWORD,
    })
    assert joined.status_code == 201
    tester_id = joined.json()["id"] if "id" in joined.json() else accounts.find_user("tester1").id
    reset = root.post(f"/api/admin/users/{tester_id}/password-reset")
    assert reset.status_code == 201
    reset_code = reset.json()["code"]
    fresh = TestClient(server.app, headers=SAME_SITE)
    assert fresh.post("/api/auth/reset-password", json={
        "code": reset_code, "password": "another long password",
    }).status_code == 200
    client = signed_in(server, "tester1", "another long password")
    me = client.get("/api/auth/me").json()
    assert me["account_type"] == "tester" and me["is_tester"]
    assert set(me["services"]) == {"embeddings", "stt"}
