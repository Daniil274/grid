"""User limits: turns at once and per day, checked where every turn starts."""

import asyncio
import json
import sqlite3

import pytest

from schemas.schemas import UserLimitsPolicy
from tests.test_accounts import Clock
from tests.test_web_chat_session import Socket, running_agent, space_for, wait_for
from web_chat.accounts import passwords
from web_chat.accounts.service import Accounts
from web_chat.accounts.store import AccountStore
from web_chat.limits import TurnLimits
from web_chat.session import chat_session


@pytest.fixture(autouse=True)
def cheap_hashing(monkeypatch):
    monkeypatch.setattr(passwords, "LOG2_N", 10)


@pytest.fixture
def clock():
    return Clock(1_790_000_000.0)  # 2026-09-21 16:53 UTC


@pytest.fixture
def accounts(tmp_path, clock):
    store = AccountStore(tmp_path / "accounts.db")
    yield Accounts(store, clock=clock)
    store.close()


class Counter:
    def __init__(self, allow=True, tokens=0):
        self.allow, self.counted, self.tokens = allow, 0, tokens
        self.recorded: list[tuple[int, int]] = []

    def count_turn(self, user_id, limit):
        if self.allow:
            self.counted += 1
        return self.allow

    def count_tokens(self, user_id, tokens_in, tokens_out):
        self.tokens += tokens_in + tokens_out
        self.recorded.append((tokens_in, tokens_out))

    def tokens_today(self, user_id):
        return self.tokens


# -- the rules -------------------------------------------------------------------


def test_a_turn_over_the_running_limit_is_refused_and_not_counted():
    counter = Counter()
    limits = TurnLimits("u", lambda: UserLimitsPolicy(running_turns=2), counter)

    assert limits.admit(running=1) is None
    assert "running" in limits.admit(running=2)
    assert counter.counted == 1


def test_a_turn_past_the_daily_limit_is_refused():
    limits = TurnLimits("u", lambda: UserLimitsPolicy(turns_per_day=5), Counter(allow=False))

    assert "today's 5 turns" in limits.admit(running=0)


def test_a_turn_past_the_daily_token_limit_is_refused():
    counter = Counter(tokens=900)
    limits = TurnLimits("u", lambda: UserLimitsPolicy(tokens_per_day=1000), counter)

    assert limits.admit(running=0) is None
    counter.tokens = 1000
    assert "1,000 tokens" in limits.admit(running=0)


def test_without_a_daily_token_limit_tokens_are_not_consulted():
    counter = Counter(tokens=10**9)
    limits = TurnLimits("u", lambda: UserLimitsPolicy(), counter)

    assert limits.admit(running=0) is None


def test_the_per_turn_token_budget_is_exposed():
    limits = TurnLimits("u", lambda: UserLimitsPolicy(max_tokens_per_turn=4096), Counter())
    assert limits.token_budget() == 4096

    limits = TurnLimits("u", lambda: UserLimitsPolicy(), Counter())
    assert limits.token_budget() is None


def test_the_policy_is_read_at_every_turn():
    policy = UserLimitsPolicy(running_turns=1)
    limits = TurnLimits("u", lambda: policy, Counter())
    assert limits.admit(running=1) is not None

    policy = UserLimitsPolicy(running_turns=3)

    assert limits.admit(running=1) is None


# -- counting per day ------------------------------------------------------------


def test_turns_are_counted_up_to_the_days_limit(accounts):
    user = accounts.create_user("alice", "correct horse battery")

    assert [accounts.count_turn(user.id, 2) for _ in range(3)] == [True, True, False]
    assert accounts.turns_today(user.id) == 2
    assert accounts.accounts()[0].turns_today == 2


def test_the_count_starts_again_on_the_next_utc_day(accounts, clock):
    user = accounts.create_user("alice", "correct horse battery")
    accounts.count_turn(user.id, 1)

    clock.now += 24 * 3600

    assert accounts.count_turn(user.id, 1)


def test_tokens_are_accumulated_across_the_day(accounts):
    user = accounts.create_user("alice", "correct horse battery")

    accounts.count_tokens(user.id, 400, 200)
    accounts.count_tokens(user.id, 300, 100)
    accounts.count_tokens(user.id, 80, 20)
    assert accounts.tokens_today(user.id) == 1100
    assert accounts.accounts()[0].tokens_today == 1100


def test_token_usage_is_reported_per_day_and_all_time(accounts, clock):
    user = accounts.create_user("alice", "correct horse battery")
    accounts.count_turn(user.id, 10)
    accounts.count_tokens(user.id, 300, 200)

    clock.now += 24 * 3600
    accounts.count_turn(user.id, 10)
    accounts.count_tokens(user.id, 40, 10)

    today = accounts.usage_today(user.id)
    assert today["tokens_in"] == 40 and today["tokens_out"] == 10
    assert today["turns"] == 1
    total = accounts.usage_totals(user.id)
    assert total == {"turns": 2, "tokens_in": 340, "tokens_out": 210}


def test_without_a_daily_token_limit_tokens_are_still_counted(accounts):
    user = accounts.create_user("alice", "correct horse battery")

    for _ in range(3):
        accounts.count_tokens(user.id, 10, 5)
    assert accounts.tokens_today(user.id) == 45


def test_without_a_daily_limit_turns_are_still_counted(accounts):
    user = accounts.create_user("alice", "correct horse battery")

    assert all(accounts.count_turn(user.id, None) for _ in range(3))
    assert accounts.turns_today(user.id) == 3


def test_a_version_1_database_gains_the_usage_table(tmp_path):
    path = tmp_path / "accounts.db"
    AccountStore(path).close()
    with sqlite3.connect(path) as db:
        db.execute("DROP TABLE usage")
        db.execute("ALTER TABLE users DROP COLUMN tier")
        db.execute("ALTER TABLE invites DROP COLUMN tier")
        # v6 put the invite's own key beside the invite.
        db.execute("ALTER TABLE invites DROP COLUMN credential_kind")
        db.execute("ALTER TABLE invites DROP COLUMN credential_hint")
        db.execute("ALTER TABLE invites DROP COLUMN credential_sealed")
        # v7 noted when the user saw the one-time early-version notice.
        db.execute("ALTER TABLE users DROP COLUMN early_notice_seen_at")
        db.execute("DROP TABLE credentials")
        # v8: tester-тип, служебные назначения, сбросы пароля и учёт служб.
        db.execute("ALTER TABLE users DROP COLUMN account_type")
        db.execute("ALTER TABLE users DROP COLUMN service_grants")
        db.execute("ALTER TABLE invites DROP COLUMN account_type")
        db.execute("ALTER TABLE invites DROP COLUMN service_grants")
        db.execute("DROP TABLE password_resets")
        db.execute("DROP TABLE service_usage")
        db.execute("PRAGMA user_version = 1")

    store = AccountStore(path)
    try:
        assert store.turns_on("nobody", "2026-09-21") == 0
    finally:
        store.close()


# -- in the chat -----------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_refused_turn_says_why_and_does_not_run():
    run, started, release, seen = running_agent()
    space, socket = space_for(run), Socket()
    space.admit_turn = lambda turn=None: "You have used today's 5 turns."
    session = asyncio.create_task(chat_session(space, socket, "ctx"))

    await socket.incoming.put('{"message":"hello"}')

    assert (await socket.event("error"))["content"] == "You have used today's 5 turns."
    await socket.event("done")
    assert seen == [] and not space.turns.is_claimed("ctx")
    await socket.incoming.put(None)
    await session


@pytest.mark.asyncio
async def test_a_queued_message_that_is_refused_stays_in_the_queue():
    run, started, release, seen = running_agent()
    space, socket = space_for(run), Socket()
    session = asyncio.create_task(chat_session(space, socket, "ctx"))
    await socket.incoming.put('{"message":"first"}')
    await asyncio.wait_for(started.wait(), 2)
    await socket.incoming.put('{"message":"later","delivery":"after_turn"}')
    await socket.event("queue")
    space.admit_turn = lambda turn=None: "Limit reached."

    release.set()  # the turn answers; the queue would move on

    assert (await socket.event("error"))["content"] == "Limit reached."
    items = (await socket.event("queue"))["items"]
    assert [item["text"] for item in items] == ["later"]
    assert seen == ["first"]

    space.admit_turn = lambda turn=None: None
    await socket.incoming.put(json.dumps({"action": "send_queued", "id": items[0]["id"]}))
    await wait_for(lambda: seen == ["first", "later"])
    await socket.incoming.put(None)
    await session


def test_a_space_applies_the_deployments_limits(tmp_path, monkeypatch):
    from tests.test_web_space import MINIMAL_CONFIG
    from web_chat.deployment import Deployment
    from web_chat.space import SpaceLayout, UserSpace

    monkeypatch.setenv("TEST_OPENROUTER_KEY", "test-key")
    config = tmp_path / "config.yaml"
    config.write_text(MINIMAL_CONFIG + "user_limits:\n  running_turns: 1\n", encoding="utf-8")
    counter = Counter()
    space = UserSpace(
        Deployment(config_path=str(config)), user_id="u", layout=SpaceLayout.under(tmp_path / "u"), turn_counter=counter
    )

    assert space.admit_turn() is None
    turn = object()
    space.turns.claim("ctx", turn)  # a turn's claim has its turn as the owner
    assert "running" in space.admit_turn()
    # The turn asking for admission is not counted against itself.
    assert "running" in space.admit_turn(object())
    assert space.admit_turn(turn) is None
    # A claim held by an operation (a compaction, a fork) is not a running turn.
    space.turns.release("ctx", turn)
    space.turns.claim("other")
    assert space.admit_turn() is None
    assert counter.counted == 3  # each admitted turn counts; refusals do not
    assert UserSpace(Deployment(config_path=str(config))).admit_turn() is None  # one user: no limits
