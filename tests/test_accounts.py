"""Accounts: passwords, invites, sessions, roles and the rate limit."""

import sqlite3

import pytest

from web_chat.accounts import passwords
from web_chat.accounts.limits import AttemptLimiter
from web_chat.accounts.service import (
    SESSION_IDLE,
    SESSION_MAX_AGE,
    SESSION_TOUCH_INTERVAL,
    AccountError,
    Accounts,
    SignInFailed,
)
from web_chat.accounts.store import AccountStore
from web_chat.vault import Cipher, Vault

PASSWORD = "correct horse battery"


@pytest.fixture(autouse=True)
def cheap_hashing(monkeypatch):
    """The lowest scrypt cost the parser accepts: the rules, not the cost, are tested."""
    monkeypatch.setattr(passwords, "LOG2_N", 10)


class Clock:
    def __init__(self, now: float = 1_000_000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def db_path(tmp_path):
    return tmp_path / "accounts.db"


@pytest.fixture
def accounts(db_path, clock):
    store = AccountStore(db_path)
    yield Accounts(store, clock=clock)
    store.close()


# -- passwords -------------------------------------------------------------------


def test_a_password_verifies_against_its_own_hash_only():
    stored = passwords.hash_password(PASSWORD)

    assert passwords.verify_password(PASSWORD, stored)
    assert not passwords.verify_password(PASSWORD + "!", stored)
    assert stored != passwords.hash_password(PASSWORD)  # salted


@pytest.mark.parametrize(
    "stored",
    ["", "plain", "scrypt$15$8$1$@@@$@@@", "scrypt$30$8$1$AAAA$AAAA", "bcrypt$15$8$1$AAAA$AAAA"],
)
def test_a_malformed_or_foreign_hash_never_matches(stored):
    assert not passwords.verify_password(PASSWORD, stored)
    assert passwords.needs_rehash(stored)


def test_a_hash_made_at_another_cost_asks_to_be_redone(monkeypatch):
    stored = passwords.hash_password(PASSWORD)
    monkeypatch.setattr(passwords, "LOG2_N", 11)

    assert passwords.verify_password(PASSWORD, stored)
    assert passwords.needs_rehash(stored)


@pytest.mark.parametrize(
    "password, username",
    [("short", ""), (" padded password ", ""), ("aaaaaaaaaaaa", ""), ("SameAsName99", "samease"), ("x" * 257, "")],
)
def test_weak_passwords_are_refused(password, username):
    if username:
        username = password.lower()
    with pytest.raises(passwords.WeakPassword):
        passwords.check_strength(password, username=username)


# -- users and invites -----------------------------------------------------------


def test_usernames_are_unique_regardless_of_case(accounts):
    accounts.create_user("Alice", PASSWORD)

    with pytest.raises(AccountError, match="taken"):
        accounts.create_user("alice", PASSWORD)


@pytest.mark.parametrize("username", ["ab", "a" * 33, "-alice", "al ice", "алиса", "a/b"])
def test_malformed_usernames_are_refused(accounts, username):
    with pytest.raises(AccountError):
        accounts.create_user(username, PASSWORD)


def test_an_invite_admits_one_user_with_its_role(accounts):
    code, invite = accounts.create_invite(None, role="admin")

    user = accounts.register(code, "carol", PASSWORD)

    assert user.role == "admin"
    assert accounts.invites()[0].used_by == user.id
    with pytest.raises(AccountError, match="not valid"):
        accounts.register(code, "dave", PASSWORD)


def test_an_expired_or_unknown_invite_admits_nobody(accounts, clock):
    code, _ = accounts.create_invite(None, ttl=60)
    clock.now += 61

    with pytest.raises(AccountError, match="not valid"):
        accounts.register(code, "carol", PASSWORD)
    with pytest.raises(AccountError, match="not valid"):
        accounts.register("made-up-code", "carol", PASSWORD)
    assert not accounts.has_users()


def test_a_failed_registration_leaves_the_invite_unspent(accounts):
    code, _ = accounts.create_invite(None)

    with pytest.raises(passwords.WeakPassword):
        accounts.register(code, "carol", "short")

    assert accounts.register(code, "carol", PASSWORD).username == "carol"


def test_a_revoked_invite_admits_nobody(accounts):
    code, invite = accounts.create_invite(None)

    assert accounts.revoke_invite(invite.id)
    with pytest.raises(AccountError):
        accounts.register(code, "carol", PASSWORD)


def test_secrets_are_stored_only_as_hashes(accounts, db_path):
    code, _ = accounts.create_invite(None)
    accounts.create_user("alice", PASSWORD)
    _, token = accounts.sign_in("alice", PASSWORD)

    # The database and its write-ahead log, where fresh rows land first.
    files = [db_path, db_path.with_name(db_path.name + "-wal")]
    raw = b"".join(path.read_bytes() for path in files if path.exists())

    for secret in (code, token, PASSWORD):
        assert secret.encode() not in raw


# -- signing in ------------------------------------------------------------------


def test_a_wrong_password_and_a_missing_user_get_the_same_answer(accounts):
    accounts.create_user("alice", PASSWORD)

    with pytest.raises(SignInFailed) as wrong:
        accounts.sign_in("alice", "not the password")
    with pytest.raises(SignInFailed) as missing:
        accounts.sign_in("nobody", PASSWORD)

    assert str(wrong.value) == str(missing.value)


def test_a_session_opens_until_it_is_idle_too_long(accounts, clock):
    user = accounts.create_user("alice", PASSWORD)
    _, token = accounts.sign_in("alice", PASSWORD)

    clock.now += SESSION_IDLE - 1
    assert accounts.user_for_session(token) == user
    clock.now += SESSION_IDLE - 1  # the read above moved the expiry on
    assert accounts.user_for_session(token) == user
    clock.now += SESSION_IDLE
    assert accounts.user_for_session(token) is None


def test_a_session_ends_at_its_maximum_age_however_often_it_is_used(accounts, clock):
    accounts.create_user("alice", PASSWORD)
    _, token = accounts.sign_in("alice", PASSWORD)
    start = clock.now

    while clock.now < start + SESSION_MAX_AGE - SESSION_TOUCH_INTERVAL:
        clock.now += SESSION_TOUCH_INTERVAL
        assert accounts.user_for_session(token) is not None
    clock.now = start + SESSION_MAX_AGE
    assert accounts.user_for_session(token) is None


def test_signing_out_ends_the_session(accounts):
    accounts.create_user("alice", PASSWORD)
    _, token = accounts.sign_in("alice", PASSWORD)

    accounts.sign_out(token)

    assert accounts.user_for_session(token) is None
    assert accounts.user_for_session("never-issued") is None


def test_a_password_change_ends_every_other_session(accounts):
    user = accounts.create_user("alice", PASSWORD)
    _, here = accounts.sign_in("alice", PASSWORD)
    _, elsewhere = accounts.sign_in("alice", PASSWORD)

    accounts.change_password(user, PASSWORD, "a new long password", token=here)

    assert accounts.user_for_session(here) == user
    assert accounts.user_for_session(elsewhere) is None
    with pytest.raises(SignInFailed):
        accounts.sign_in("alice", PASSWORD)
    accounts.sign_in("alice", "a new long password")


def test_a_password_change_needs_the_current_password(accounts):
    user = accounts.create_user("alice", PASSWORD)
    _, token = accounts.sign_in("alice", PASSWORD)

    with pytest.raises(AccountError, match="current password"):
        accounts.change_password(user, "wrong", "a new long password", token=token)


def test_a_stored_hash_is_upgraded_at_sign_in(accounts, db_path, monkeypatch):
    accounts.create_user("alice", PASSWORD)
    monkeypatch.setattr(passwords, "LOG2_N", 11)

    accounts.sign_in("alice", PASSWORD)

    stored = sqlite3.connect(db_path).execute("SELECT password_hash FROM users").fetchone()[0]
    assert stored.startswith("scrypt$11$")


# -- admins ----------------------------------------------------------------------


def test_disabling_a_user_ends_their_sessions_and_sign_in(accounts):
    admin = accounts.create_user("root", PASSWORD, role="admin")
    user = accounts.create_user("alice", PASSWORD)
    _, token = accounts.sign_in("alice", PASSWORD)

    accounts.set_disabled(admin, user.id, True)

    assert accounts.user_for_session(token) is None
    with pytest.raises(SignInFailed, match="disabled"):
        accounts.sign_in("alice", PASSWORD)
    accounts.set_disabled(admin, user.id, False)
    accounts.sign_in("alice", PASSWORD)


def test_the_last_active_admin_stays(accounts):
    root = accounts.create_user("root", PASSWORD, role="admin")
    other = accounts.create_user("other", PASSWORD, role="admin")

    accounts.set_disabled(root, other.id, True)
    with pytest.raises(AccountError, match="at least one active admin"):
        accounts.set_role(other, root.id, "user")
    with pytest.raises(AccountError, match="your own account"):
        accounts.set_disabled(root, root.id, True)


def test_a_role_change_takes_effect_at_the_next_sign_in(accounts):
    root = accounts.create_user("root", PASSWORD, role="admin")
    user = accounts.create_user("alice", PASSWORD)
    _, token = accounts.sign_in("alice", PASSWORD)

    accounts.set_role(root, user.id, "admin")

    assert accounts.user_for_session(token) is None
    promoted, _ = accounts.sign_in("alice", PASSWORD)
    assert promoted.is_admin


def test_the_database_refuses_a_newer_schema(db_path):
    AccountStore(db_path).close()
    with sqlite3.connect(db_path) as db:
        db.execute("PRAGMA user_version = 99")

    with pytest.raises(RuntimeError, match="newer than this code"):
        AccountStore(db_path)


# -- rate limit ------------------------------------------------------------------


def test_the_limiter_refuses_past_the_limit_until_the_window_moves_on(clock):
    limiter = AttemptLimiter(limit=3, window=60, clock=clock)

    for _ in range(3):
        assert limiter.retry_after("k") == 0
        limiter.fail("k")
    assert limiter.retry_after("k") == pytest.approx(60)
    clock.now += 30
    assert limiter.retry_after("k") == pytest.approx(30)
    clock.now += 30
    assert limiter.retry_after("k") == 0


def test_a_success_clears_the_count_and_idle_keys_are_pruned(clock):
    limiter = AttemptLimiter(limit=1, window=60, clock=clock)
    limiter.fail("a")
    limiter.forget("a")
    assert limiter.retry_after("a") == 0

    limiter.fail("b")
    clock.now += 61
    limiter.prune()
    assert limiter._failures == {}


def test_asking_about_a_key_records_nothing(clock):
    """Only failures take memory: a spray of names that sign in fine leaves no trace."""
    limiter = AttemptLimiter(limit=1, window=60, clock=clock)

    assert limiter.retry_after("never-failed") == 0
    assert limiter._failures == {}


def test_expired_sessions_are_purged(accounts, clock):
    accounts.create_user("alice", PASSWORD)
    _, token = accounts.sign_in("alice", PASSWORD)
    clock.now += SESSION_IDLE

    assert accounts.purge_expired_sessions() == 1
    assert accounts.user_for_session(token) is None


def test_users_and_invites_carry_a_tier_the_admin_can_change(tmp_path):
    from web_chat.accounts import open_accounts
    from web_chat.accounts.service import AccountError

    accounts = open_accounts(tmp_path)
    admin = accounts.create_user("admin1", "correct horse battery staple", role="admin")
    assert accounts.tier_of(admin.id) == ""  # unassigned: the server's default tier
    code, invite = accounts.create_invite(admin, tier="friend")
    assert invite.tier == "friend"
    friend = accounts.register(code, "friend1", "correct horse battery staple")
    assert friend.tier == "friend" and accounts.tier_of(friend.id) == "friend"
    accounts.set_tier(friend.id, "new")
    assert accounts.tier_of(friend.id) == "new"
    assert accounts.user(friend.id).tier == "new"
    accounts.set_tier(friend.id, "")
    assert accounts.tier_of(friend.id) == ""
    for bad in ("Friend", "a b", "1x", "x" * 40):
        with pytest.raises(AccountError):
            accounts.set_tier(friend.id, bad)
    with pytest.raises(AccountError):
        accounts.set_tier("missing", "new")
    assert accounts.accounts()[1].to_dict()["tier"] == ""


def test_a_database_from_before_tiers_gets_the_columns_and_empty_tiers(tmp_path):
    import sqlite3

    from web_chat.accounts.store import AccountStore, MIGRATIONS

    path = tmp_path / "accounts.db"
    old = sqlite3.connect(path)
    for number, script in enumerate(MIGRATIONS[:3], start=1):
        for statement in filter(str.strip, script.split(";")):
            old.execute(statement)
    old.execute("PRAGMA user_version = 3")
    old.execute("INSERT INTO users VALUES ('u1', 'olduser', 'h', 'user', 0, 1.0)")
    old.commit()
    old.close()
    store = AccountStore(path)
    assert store.user_by_id("u1").user.tier == ""


# -- invites that carry a provider key -------------------------------------------

KEY = "sk-or-v1-abcdefghijklmnop"


@pytest.fixture
def keyed(db_path, clock):
    """An accounts service whose vault keeps an invite's key, the store, and a way
    to build the same service over the same rows with another vault."""
    from types import SimpleNamespace

    store = AccountStore(db_path)

    def service(vault):
        return Accounts(store, vault=vault, clock=clock)

    def another_vault():
        return Vault(store, Cipher([Cipher.new_key()]), clock=clock)

    vault = another_vault()
    yield SimpleNamespace(accounts=service(vault), store=store, vault=vault, service=service, another_vault=another_vault)
    store.close()


def test_an_invite_with_a_key_shows_its_provider_and_a_hint_never_the_secret(keyed):
    import json

    code, invite = keyed.accounts.create_invite(None, credential_kind="openrouter", credential_secret=KEY)

    listed = keyed.accounts.invites()[0].to_dict()
    assert listed["credential_kind"] == "openrouter"
    assert listed["credential_hint"] == "OpenRouter · …mnop"
    assert KEY not in json.dumps({"invite": listed, "code": code})
    assert invite.credential_hint == listed["credential_hint"]
    sealed = keyed.store.invites()[0].credential_sealed
    assert sealed and b"abcdefgh" not in sealed  # sealed, not merely stored beside the invite


def test_a_short_key_is_shown_by_its_provider_alone(keyed):
    _, invite = keyed.accounts.create_invite(None, credential_kind="openai", credential_secret="sk-12345678")

    assert invite.credential_hint == "OpenAI API"


def test_registering_with_an_invite_puts_its_key_in_the_new_users_vault(keyed):
    import asyncio

    code, _ = keyed.accounts.create_invite(None, credential_kind="openrouter", credential_secret=KEY)

    user = keyed.accounts.register(code, "carol", PASSWORD)

    assert keyed.vault.has(user.id, "openrouter")
    assert [row["hint"] for row in keyed.vault.listing(user.id)] == ["…mnop"]
    credential = asyncio.run(keyed.vault.credential(user.id, "openrouter"))
    assert (credential.secret, credential.source) == (KEY, "own")
    # The invite keeps no copy of the key once it is the user's.
    spent = keyed.store.invites()[0]
    assert (spent.used_by, spent.used_at is not None, spent.credential_sealed) == (user.id, True, None)


def test_an_invite_without_a_key_hands_over_nothing(keyed):
    code, invite = keyed.accounts.create_invite(None)

    user = keyed.accounts.register(code, "carol", PASSWORD)

    assert (invite.credential_kind, invite.credential_hint) == ("", "")
    assert keyed.vault.listing(user.id) == []


def test_a_key_that_does_not_open_leaves_no_user_and_the_invite_unspent(keyed):
    code, _ = keyed.accounts.create_invite(None, credential_kind="openai", credential_secret=KEY)
    other_key = keyed.service(keyed.another_vault())  # the operator changed GRID_SECRETS_KEY

    with pytest.raises(AccountError, match="cannot be opened"):
        other_key.register(code, "carol", PASSWORD)

    assert not other_key.has_users()
    assert other_key.invites()[0].used_at is None
    assert keyed.accounts.register(code, "carol", PASSWORD).username == "carol"


def test_a_vault_that_refuses_the_key_leaves_no_user_and_the_invite_unspent(keyed, monkeypatch):
    code, _ = keyed.accounts.create_invite(None, credential_kind="openai", credential_secret=KEY)

    def refuse(user_id, kind, secret):
        raise ValueError("the credential store is full")

    monkeypatch.setattr(keyed.vault, "put_api_key", refuse)

    with pytest.raises(AccountError, match="cannot be stored"):
        keyed.accounts.register(code, "carol", PASSWORD)

    assert not keyed.accounts.has_users()
    assert keyed.accounts.invites()[0].used_at is None
    monkeypatch.undo()
    assert keyed.accounts.register(code, "carol", PASSWORD).username == "carol"


@pytest.mark.parametrize(
    "kind, secret, said",
    [
        ("openrouter", "", "both"),
        ("", KEY, "both"),
        ("no-such-provider", KEY, "Unknown provider"),
        ("openrouter", "short", "8-400"),
        ("openrouter", "sk-or v1 abcdefgh", "no spaces"),
    ],
)
def test_a_key_needs_a_known_provider_and_a_plausible_secret(keyed, kind, secret, said):
    with pytest.raises(AccountError, match=said):
        keyed.accounts.create_invite(None, credential_kind=kind, credential_secret=secret)

    assert keyed.accounts.invites() == []


def test_a_server_without_a_vault_cannot_take_a_key(accounts):
    with pytest.raises(AccountError, match="GRID_SECRETS_KEY"):
        accounts.create_invite(None, credential_kind="openrouter", credential_secret=KEY)

    assert accounts.invites() == []
    assert accounts.create_invite(None)[1].credential_kind == ""


def test_revoking_an_invite_takes_its_key_with_it(keyed):
    code, invite = keyed.accounts.create_invite(None, credential_kind="openrouter", credential_secret=KEY)

    assert keyed.accounts.revoke_invite(invite.id)

    assert keyed.store.invites() == []  # the row, and the sealed key in it, is gone
    with pytest.raises(AccountError, match="not valid"):
        keyed.accounts.register(code, "carol", PASSWORD)
