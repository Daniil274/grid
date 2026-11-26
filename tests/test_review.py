"""Reviews: evidence frozen behind an answer, scrubbed, stored, filed by its user only."""

import json
import sqlite3
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from core.context import ContextManager
from schemas.schemas import AgentConfig, ModelConfig, ReviewPolicy, ToolConfig
from web_chat.identity import User
from web_chat.review import evidence as evidence_module
from web_chat.review.desk import ReviewDesk, ReviewRefused
from web_chat.review.evidence import EvidenceError, collect, collect_general, conversation_exists
from web_chat.review.redact import Redactor, environment_secrets
from web_chat.review.store import Review, ReviewStore
from web_chat.review.workbench import Workbench
from web_chat.server import WebChatServer
from web_chat.spaces import SpacePool
from web_chat.turns import TurnBoard

ALICE = User(id="a" * 32, username="alice", role="user")
SAME_SITE = {"Origin": "http://testserver"}


# -- a space with a real conversation ---------------------------------------------
class Registry:
    def __init__(self) -> None:
        self._config = SimpleNamespace(
            agents={"coder": AgentConfig(name="Coder", model="fast", tools=["bash_tool"])},
            tools={"bash_tool": ToolConfig(type="function", name="bash_tool", env_vars={"TOKEN": "tool-env-secret"})},
            models={"fast": ModelConfig(name="gpt-x", provider="openrouter")},
        )

    def keys(self):
        return ["engineering"]

    def default_key(self):
        return "engineering"

    def config(self, key):
        return SimpleNamespace(config=self._config)


class Space:
    def __init__(self, root: Path) -> None:
        self.user_id = ALICE.id
        self.turns = TurnBoard()
        self.registry = Registry()
        self.agent_sessions_path = root / "agent_sessions.db"
        self.manager = ContextManager(max_history=100, persist_path=str(root / "conversations.json"))
        self.context_id = self.manager.start_new_context()
        self.manager.update_context_metadata(self.context_id, {"routed_system": "engineering", "routed_agent": "coder"})

    def context_manager(self):
        return self.manager

    @property
    def idle(self):
        return True

    async def close(self):
        return None

    def say(self, role: str, text: str, **metadata) -> str:
        self.manager.add_message(role, text, metadata or None)
        return self.manager.conversation_view(self.context_id)["messages"][-1].metadata["message_id"]

    def session_items(self, *items: dict) -> None:
        with sqlite3.connect(self.agent_sessions_path) as db:
            db.execute("CREATE TABLE IF NOT EXISTS agent_messages (id INTEGER PRIMARY KEY, session_id TEXT, message_data TEXT)")
            for item in items:
                db.execute(
                    "INSERT INTO agent_messages (session_id, message_data) VALUES (?, ?)",
                    (f"agent_coder_{self.context_id}", json.dumps(item)),
                )


@pytest.fixture
def space(tmp_path):
    return Space(tmp_path)


# -- redaction ------------------------------------------------------------------------
def test_secrets_are_scrubbed_by_value_and_by_shape():
    redactor = Redactor({"OPENROUTER_API_KEY": "or-key-1234567890"})

    text = redactor.text(
        "key or-key-1234567890, sk-abcdefghijklmnopqrstuv, Authorization: Bearer abcdefghijklmnop.qrst "
        "-----BEGIN RSA PRIVATE KEY-----\nMIIE\n-----END RSA PRIVATE KEY-----"
    )

    assert "or-key-1234567890" not in text and "[redacted: OPENROUTER_API_KEY]" in text
    assert "sk-abc" not in text and "abcdefghijklmnop.qrst" not in text and "MIIE" not in text


def test_only_secret_looking_environment_values_count():
    found = environment_secrets({"OPENROUTER_API_KEY": "or-key-1234567890", "PATH": "/usr/bin:/bin", "GH_TOKEN": "short"})

    assert found == {"OPENROUTER_API_KEY": "or-key-1234567890"}


def test_long_text_is_cut_and_says_how_much():
    text = Redactor({}, max_text=10).text("x" * 25)

    assert text.startswith("x" * 10) and "15 more characters left out" in text


# -- evidence -------------------------------------------------------------------------
def test_the_evidence_is_what_the_answer_had_and_did(space):
    space.say("user", "list the files")
    answer = space.say(
        "assistant", "done: a.txt", agent="coder", turn_id="t1",
        trace=[{"id": "s1", "kind": "tool", "title": "bash_tool", "body": "ls\na.txt"}],
    )
    space.say("user", "and now?")
    space.say("assistant", "b.txt too", agent="coder")
    space.session_items({"role": "user", "content": "list the files"}, {"type": "function_call", "name": "bash_tool"})

    found = collect(space, space.context_id, answer, redactor=Redactor({}))

    assert found["target"] == {
        "context_id": space.context_id, "message_id": answer, "system": "engineering", "agent": "coder", "turn_id": "t1",
    }
    assert [m["content"] for m in found["conversation"]["messages"]] == ["list the files", "done: a.txt"]
    assert found["turn"]["steps"][0]["title"] == "bash_tool"
    assert found["agent_session"]["items"][1] == {"type": "function_call", "name": "bash_tool"}
    assert found["config"]["agent"]["tools"] == ["bash_tool"]
    assert found["config"]["models"]["fast"]["name"] == "gpt-x"
    assert set(found["config"]["models"]["fast"]) == {"name", "provider", "temperature", "max_tokens", "context_window", "reasoning"}
    # A later answer would have replaced the model context: an older one gets none.
    assert found["model_context"]["assembly"] is None and found["model_context"]["note"]


def test_the_latest_answer_carries_the_model_context(space):
    space.manager.update_context_metadata(
        space.context_id, {"last_context_assembly": {"sections": [{"key": "base", "content": "You are Coder."}]}}
    )
    space.say("user", "hi")
    answer = space.say("assistant", "hello", agent="coder")

    found = collect(space, space.context_id, answer, redactor=Redactor({}))

    assert found["model_context"]["assembly"]["sections"][0]["content"] == "You are Coder."
    assert found["model_context"]["note"] is None


def test_the_turn_brings_only_its_own_agent_runs(space):
    from datetime import datetime

    from schemas.schemas import AgentExecution

    def run(name, at):
        space.manager.add_execution(AgentExecution(agent_name=name, input_message="x", start_time=at, context_id=space.context_id))

    space.say("user", "first")
    space.say("assistant", "one", agent="coder")
    earlier = datetime.now().timestamp()
    run("earlier-turn", earlier - 3600)
    space.say("user", "second")
    run("this-turn", datetime.now().timestamp())
    answer = space.say("assistant", "two", agent="coder")

    found = collect(space, space.context_id, answer, redactor=Redactor({}))

    assert [run["agent_name"] for run in found["turn"]["executions"]] == ["this-turn"]


def test_tool_environment_and_provider_details_stay_out(space):
    space.say("user", "hi")
    answer = space.say("assistant", "hello", agent="coder")

    found = collect(space, space.context_id, answer, redactor=Redactor({}))

    assert "env_vars" not in found["config"]["tools"]["bash_tool"]
    assert "tool-env-secret" not in json.dumps(found)


def test_only_an_agents_answer_can_be_reviewed(space):
    question = space.say("user", "hi")

    with pytest.raises(EvidenceError):
        collect(space, space.context_id, question)
    with pytest.raises(EvidenceError):
        collect(space, space.context_id, "no-such-message")


def test_grid_version_names_the_running_commit():
    evidence_module.grid_version.cache_clear()

    version = evidence_module.grid_version()

    assert version["commit"] is None or len(version["commit"]) == 40



# -- a report filed outside a chat -----------------------------------------------------
def test_a_report_from_a_page_has_the_page_and_the_browser_errors():
    found = collect_general(
        note="  the systems page is blank  ", page="/systems",
        client_errors=["TypeError: x is not a function", "  "], redactor=Redactor({}),
    )

    assert found["kind"] == "general" and found["note"] == "the systems page is blank"
    assert found["client"] == {"page": "/systems", "errors": ["TypeError: x is not a function"]}
    assert found["target"]["context_id"] == "" and found["target"]["message_id"] == ""
    assert found["conversation"]["messages"] == []
    assert found["grid"]["commit"] is None or len(found["grid"]["commit"]) == 40


def test_a_page_report_keeps_the_page_title():
    """The address may carry a proxy prefix; the title names the screen."""
    found = collect_general(
        note="slow", page="/grid/?project=1", page_title="  Grid Chat  ", redactor=Redactor({}),
    )

    assert found["client"] == {"page": "/grid/?project=1", "title": "Grid Chat"}


def test_the_client_part_is_scrubbed_and_bounded():
    found = collect_general(
        note="x", page="/p?" + "a" * 900, client_errors="sk-abcdefghijklmnopqrstuv",
        redactor=Redactor({"OPENROUTER_API_KEY": "or-key-1234567890"}),
    )

    assert len(found["client"]["page"]) <= 500
    assert "sk-abc" not in json.dumps(found["client"])


def test_a_conversation_is_frozen_whole_while_it_has_no_answer(space):
    space.say("user", "hi there")

    found = collect(space, space.context_id, redactor=Redactor({}))

    assert found["target"]["context_id"] == space.context_id and found["target"]["message_id"] == ""
    assert [message["content"] for message in found["conversation"]["messages"]] == ["hi there"]


def test_an_answer_can_be_collected_by_its_conversation_alone(space):
    space.say("user", "list the files")
    answer = space.say("assistant", "done: a.txt", agent="coder")
    space.say("user", "thanks")

    found = collect(space, space.context_id, page="/", client_errors=["boom"], redactor=Redactor({}))

    assert found["target"]["message_id"] == answer
    assert found["client"] == {"page": "/", "errors": ["boom"]}


def test_a_conversation_is_known_only_when_it_exists(space):
    assert conversation_exists(space, space.context_id) is True
    assert conversation_exists(space, "nope") is False
    assert conversation_exists(space, "") is False


# -- store ----------------------------------------------------------------------------
def _review(review_id: str = "r1", **changes) -> Review:
    fields = dict(
        id=review_id, created_at=100.0, user_id=ALICE.id, username="alice", context_id="ctx-1", message_id="m1",
        system="engineering", agent="coder", note="wrong file", status="new", origin="user",
    )
    return Review(**{**fields, **changes})


def test_a_review_is_stored_with_its_evidence(tmp_path):
    store = ReviewStore(tmp_path)
    store.add(_review(), {"target": {"message_id": "m1"}})

    assert store.get("r1") == _review()
    assert store.evidence("r1") == {"target": {"message_id": "m1"}}
    assert store.of_user(ALICE.id) == [_review()]
    assert store.set_status("r1", "in_review") and store.get("r1").status == "in_review"
    store.close()


def test_the_daily_count_is_of_reviews_the_user_filed(tmp_path):
    store = ReviewStore(tmp_path)
    store.add(_review("r1", created_at=10.0), {})
    store.add(_review("r2", created_at=20.0), {})
    store.add(_review("r3", created_at=20.0, origin="admin", opened_by="b" * 32), {})

    assert store.count_filed_since(ALICE.id, 15.0) == 1
    store.close()


def test_a_review_id_is_never_a_path(tmp_path):
    store = ReviewStore(tmp_path)

    with pytest.raises(ValueError):
        store.evidence("../accounts")
    store.close()


# -- desk -----------------------------------------------------------------------------
def _desk(tmp_path, **policy) -> ReviewDesk:
    return ReviewDesk(ReviewStore(tmp_path / "reviews"), lambda: ReviewPolicy(**policy), clock=lambda: 1000.0)


async def test_filing_freezes_the_answer(tmp_path, space):
    space.say("user", "hi")
    answer = space.say("assistant", "hello", agent="coder")
    desk = _desk(tmp_path)

    review = await desk.file(space, ALICE, space.context_id, answer, "  it ignored me  ")

    assert review.note == "it ignored me" and review.agent == "coder" and review.origin == "user"
    assert desk.store.evidence(review.id)["target"]["message_id"] == answer


@pytest.mark.parametrize(
    "policy,note,status",
    [({"enabled": False}, "", 403), ({"max_note_chars": 3}, "too long", 400)],
)
async def test_the_policy_decides_what_may_be_filed(tmp_path, space, policy, note, status):
    space.say("user", "hi")
    answer = space.say("assistant", "hello", agent="coder")

    with pytest.raises(ReviewRefused) as refused:
        await _desk(tmp_path, **policy).file(space, ALICE, space.context_id, answer, note)

    assert refused.value.status == status


async def test_a_user_files_at_most_the_daily_number(tmp_path, space):
    space.say("user", "hi")
    answer = space.say("assistant", "hello", agent="coder")
    desk = _desk(tmp_path, reviews_per_day=1)
    await desk.file(space, ALICE, space.context_id, answer, "")

    with pytest.raises(ReviewRefused) as refused:
        await desk.file(space, ALICE, space.context_id, answer, "")

    assert refused.value.status == 429


# -- routes ---------------------------------------------------------------------------
async def _alice(connection):
    return ALICE


def test_a_user_files_a_review_from_their_chat_and_sees_it(tmp_path, space):
    space.say("user", "hi")
    answer = space.say("assistant", "hello", agent="coder")
    server = WebChatServer(
        SimpleNamespace(voice_enabled=lambda: False), SpacePool(lambda user_id: space), identify=_alice,
        warm_user=None, reviews=_desk(tmp_path), trusted_hosts=("testserver",),
    )
    client = TestClient(server.app, headers=SAME_SITE)

    filed = client.post(f"/api/chat/conversations/{space.context_id}/reviews", json={"message_id": answer, "note": "why?"})
    missing = client.post(f"/api/chat/conversations/{space.context_id}/reviews", json={"message_id": "nope"})
    mine = client.get("/api/reviews")

    assert filed.status_code == 201 and filed.json()["note"] == "why?"
    assert "opened_by" not in filed.json() and "user_id" not in filed.json()
    assert missing.status_code == 404
    assert [row["id"] for row in mine.json()] == [filed.json()["id"]]


# -- admins ---------------------------------------------------------------------------
BOSS = User(id="b" * 32, username="boss", role="admin")


def _clients(tmp_path, space, **policy):
    """Alice and an admin on one server; the X-User header says who asks.

    Without accounts the routes know no user but the asking admin, so the
    admin's "own" chats here are the shared test space.
    """
    users = {ALICE.id: ALICE, BOSS.id: BOSS}

    async def identify(connection):
        return users[connection.headers["X-User"]]

    server = WebChatServer(
        SimpleNamespace(voice_enabled=lambda: False), SpacePool(lambda user_id: space), identify=identify,
        warm_user=None, reviews=_desk(tmp_path, **policy), trusted_hosts=("testserver",),
    )
    return (
        TestClient(server.app, headers={**SAME_SITE, "X-User": ALICE.id}),
        TestClient(server.app, headers={**SAME_SITE, "X-User": BOSS.id}),
    )


def test_admins_read_every_review_with_its_evidence_and_move_it_on(tmp_path, space):
    space.say("user", "hi")
    answer = space.say("assistant", "hello", agent="coder")
    as_alice, as_boss = _clients(tmp_path, space)
    filed = as_alice.post(f"/api/chat/conversations/{space.context_id}/reviews", json={"message_id": answer}).json()

    listed = as_boss.get("/api/admin/reviews").json()
    case = as_boss.get(f"/api/admin/reviews/{filed['id']}").json()
    moved = as_boss.patch(f"/api/admin/reviews/{filed['id']}", json={"status": "in_review"})

    assert [row["username"] for row in listed["reviews"]] == ["alice"] and listed["admin_any_chat"] is False
    assert case["evidence"]["target"]["message_id"] == answer
    assert moved.status_code == 200 and as_alice.get("/api/reviews").json()[0]["status"] == "in_review"
    assert as_alice.get("/api/admin/reviews").status_code == 403
    assert as_boss.patch(f"/api/admin/reviews/{filed['id']}", json={"status": "gone"}).status_code == 422


def test_unreported_chats_stay_closed_to_admins_by_default(tmp_path, space):
    _, as_boss = _clients(tmp_path, space)

    assert as_boss.get(f"/api/admin/review-chats/{BOSS.id}").status_code == 403


def test_with_the_policy_an_admin_picks_an_answer_and_opens_a_review(tmp_path, space, caplog):
    space.say("user", "hi")
    answer = space.say("assistant", "hello", agent="coder")
    as_alice, as_boss = _clients(tmp_path, space, admin_any_chat=True)

    chats = as_boss.get(f"/api/admin/review-chats/{BOSS.id}").json()
    answers = as_boss.get(f"/api/admin/review-chats/{BOSS.id}/{space.context_id}").json()
    with caplog.at_level("WARNING", logger="grid.web_chat.review.audit"):
        opened = as_boss.post(
            f"/api/admin/review-chats/{BOSS.id}/{space.context_id}/reviews", json={"message_id": answer, "note": "check"}
        ).json()

    assert space.context_id in [chat["id"] for chat in chats]
    assert answers == [{"id": answer, "agent": "coder", "timestamp": answers[0]["timestamp"], "preview": "hello"}]
    assert opened["origin"] == "admin" and opened["opened_by"] == BOSS.id
    assert any("opened review" in record.getMessage() for record in caplog.records)
    assert as_alice.get(f"/api/admin/review-chats/{ALICE.id}").status_code == 403
    assert as_boss.get("/api/admin/review-chats/nobody").status_code == 404


async def test_a_review_an_admin_opened_shows_in_its_owners_list(tmp_path, space):
    space.say("user", "hi")
    answer = space.say("assistant", "hello", agent="coder")
    desk = _desk(tmp_path, admin_any_chat=True)

    review = await desk.open(space, BOSS, ALICE, space.context_id, answer, "")

    assert review.user_id == ALICE.id and review.opened_by == BOSS.id
    assert [mine.id for mine in desk.of_user(ALICE)] == [review.id]
    # An admin's review is not the user's: it does not count against their day.
    assert desk.store.count_filed_since(ALICE.id, 0) == 0


def test_the_review_page_is_there_only_with_reviews(tmp_path, space):
    def page(reviews):
        server = WebChatServer(
            SimpleNamespace(voice_enabled=lambda: False), SpacePool(lambda user_id: space), identify=_alice,
            warm_user=None, reviews=reviews, trusted_hosts=("testserver",),
        )
        return TestClient(server.app).get("/admin/review", follow_redirects=False)

    shown = page(_desk(tmp_path))

    assert shown.status_code == 200 and "Grid Reviews" in shown.text
    assert page(None).status_code == 404


# -- a report from any page, and the triage agents --------------------------------------
def test_the_store_keeps_small_settings_beside_the_reviews(tmp_path):
    store = ReviewStore(tmp_path)

    assert store.meta("early_notice_seen:u") is None
    store.set_meta("early_notice_seen:u", "1.0")
    store.set_meta("early_notice_seen:u", "2.0")

    assert store.meta("early_notice_seen:u") == "2.0"
    store.close()


class RecordingAgents:
    """Stands in for ReviewAgents: records who was handed to the triage agents."""

    def __init__(self) -> None:
        self.started: list[str] = []

    def autostart(self, review_id: str) -> None:
        self.started.append(review_id)


async def test_a_report_from_a_page_is_frozen_without_a_conversation(tmp_path):
    desk = _desk(tmp_path)

    review = await desk.file_general(ALICE, "  the systems page is blank  ", page="  /systems  ",
                                     page_title="Grid Systems",
                                     client_errors=["TypeError: x is not a function"])

    evidence = desk.store.evidence(review.id)
    assert review.context_id == "" and review.message_id == "" and review.system == "/systems"
    assert review.note == "the systems page is blank" and review.origin == "user"
    assert evidence["kind"] == "general"
    assert evidence["client"]["page"] == "/systems"
    assert evidence["client"]["title"] == "Grid Systems"
    assert evidence["client"]["errors"] == ["TypeError: x is not a function"]


@pytest.mark.parametrize("policy,status", [({"enabled": False}, 403), ({"max_note_chars": 3}, 400)])
async def test_the_policy_decides_what_may_be_reported_from_a_page(tmp_path, policy, status):
    with pytest.raises(ReviewRefused) as refused:
        await _desk(tmp_path, **policy).file_general(ALICE, "too long a note")

    assert refused.value.status == status


async def test_filing_hands_the_review_to_the_triage_agents_at_once(tmp_path, space):
    space.say("user", "hi")
    answer = space.say("assistant", "hello", agent="coder")
    desk = _desk(tmp_path)
    agents = RecordingAgents()
    desk.agents = agents

    review = await desk.file(space, ALICE, space.context_id, answer, "wrong")

    assert agents.started == [review.id]


async def test_with_auto_analyze_off_nothing_starts_by_itself(tmp_path, space):
    space.say("user", "hi")
    answer = space.say("assistant", "hello", agent="coder")
    desk = _desk(tmp_path, auto_analyze=False)
    agents = RecordingAgents()
    desk.agents = agents

    await desk.file(space, ALICE, space.context_id, answer, "wrong")

    assert agents.started == []


async def test_a_triage_that_cannot_start_does_not_cost_the_review(tmp_path, space):
    space.say("user", "hi")
    answer = space.say("assistant", "hello", agent="coder")
    desk = _desk(tmp_path)

    class Broken:
        def autostart(self, review_id: str) -> None:
            raise RuntimeError("the loop is gone")

    desk.agents = Broken()

    review = await desk.file(space, ALICE, space.context_id, answer, "wrong")

    assert desk.store.get(review.id) is not None


# -- routes: POST /api/reviews -----------------------------------------------------------
def test_a_report_can_be_filed_from_any_page(tmp_path, space):
    desk = _desk(tmp_path)
    server = WebChatServer(
        SimpleNamespace(voice_enabled=lambda: False), SpacePool(lambda user_id: space), identify=_alice,
        warm_user=None, reviews=desk, trusted_hosts=("testserver",),
    )
    client = TestClient(server.app, headers=SAME_SITE)

    filed = client.post("/api/reviews", json={
        "note": "the systems page is blank", "page": "/systems",
        "client_errors": ["TypeError: x is not a function"],
    })
    blank = client.post("/api/reviews", json={"note": ""})

    assert filed.status_code == 201
    assert filed.json()["context_id"] == "" and filed.json()["note"] == "the systems page is blank"
    evidence = desk.store.evidence(filed.json()["id"])
    assert evidence["client"] == {"page": "/systems", "errors": ["TypeError: x is not a function"]}
    assert blank.status_code == 422


def test_a_report_from_a_chat_names_the_answer_it_is_about(tmp_path, space):
    space.say("user", "list the files")
    answer = space.say("assistant", "done: a.txt", agent="coder")
    desk = _desk(tmp_path)
    server = WebChatServer(
        SimpleNamespace(voice_enabled=lambda: False), SpacePool(lambda user_id: space), identify=_alice,
        warm_user=None, reviews=desk, trusted_hosts=("testserver",),
    )
    client = TestClient(server.app, headers=SAME_SITE)

    filed = client.post("/api/reviews", json={
        "note": "it listed the wrong files", "context_id": space.context_id, "message_id": answer, "page": "/",
    })

    assert filed.status_code == 201 and filed.json()["context_id"] == space.context_id
    evidence = desk.store.evidence(filed.json()["id"])
    assert evidence["target"]["message_id"] == answer and evidence["client"]["page"] == "/"


def test_an_unknown_conversation_files_a_report_about_the_site(tmp_path, space):
    desk = _desk(tmp_path)
    server = WebChatServer(
        SimpleNamespace(voice_enabled=lambda: False), SpacePool(lambda user_id: space), identify=_alice,
        warm_user=None, reviews=desk, trusted_hosts=("testserver",),
    )
    client = TestClient(server.app, headers=SAME_SITE)

    filed = client.post("/api/reviews", json={"note": "still broken", "context_id": "no-such-conversation"})

    assert filed.status_code == 201 and filed.json()["context_id"] == ""
    assert desk.store.evidence(filed.json()["id"])["kind"] == "general"


# -- routes: the triage report and its download -----------------------------------------
class WorkbenchAgents:
    """Stands in for ReviewAgents: a workbench directory per review, nothing running."""

    def __init__(self, root: Path) -> None:
        self.root = root

    def workbench(self, review_id: str) -> Workbench:
        return Workbench(self.root / review_id)

    def autostart(self, review_id: str) -> None:
        """Nothing runs here: the tests write the report the agents would have."""


REPORT = {
    "kind": "bug", "severity": "high", "title": "The systems page renders nothing",
    "summary": "The page is blank after the last change.", "root_cause": "A missing import in systems.js.",
    "affected_files": ["web_chat/js/systems/page.js"], "recommendation": "Import the icon.",
    "draft_patch": "",
}


def _triage_clients(tmp_path, space, agents):
    users = {ALICE.id: ALICE, BOSS.id: BOSS}

    async def identify(connection):
        return users[connection.headers["X-User"]]

    desk = ReviewDesk(ReviewStore(tmp_path / "reviews"), ReviewPolicy, agents=agents)
    server = WebChatServer(
        SimpleNamespace(voice_enabled=lambda: False), SpacePool(lambda user_id: space), identify=identify,
        warm_user=None, reviews=desk, trusted_hosts=("testserver",),
    )
    return desk, (
        TestClient(server.app, headers={**SAME_SITE, "X-User": ALICE.id}),
        TestClient(server.app, headers={**SAME_SITE, "X-User": BOSS.id}),
    )


def test_admins_see_the_triage_badges_the_report_and_download_it(tmp_path, space):
    space.say("user", "hi")
    space.say("assistant", "hello", agent="coder")
    desk, (as_alice, as_boss) = _triage_clients(tmp_path, space, WorkbenchAgents(tmp_path / "work"))
    filed = as_alice.post("/api/reviews", json={"note": "the page is blank", "page": "/systems"}).json()

    # Before the triage agents have written anything there is no report, and no badges.
    listed = as_boss.get("/api/admin/reviews").json()["reviews"]
    assert listed[0]["triage"] is None
    assert as_boss.get(f"/api/admin/reviews/{filed['id']}").json()["report"] is None

    bench = Workbench(tmp_path / "work" / filed["id"])
    bench.root.mkdir(parents=True)
    (bench.root / "report.json").write_text(json.dumps(REPORT), encoding="utf-8")
    (bench.root / "report.md").write_text(
        "# The systems page renders nothing\n\n## Root cause\n\nA missing import in systems.js.\n", encoding="utf-8"
    )

    listed = as_boss.get("/api/admin/reviews").json()["reviews"]
    case = as_boss.get(f"/api/admin/reviews/{filed['id']}").json()
    download = as_boss.get(f"/api/admin/reviews/{filed['id']}/report.md")

    assert listed[0]["triage"] == {"kind": "bug", "severity": "high", "title": "The systems page renders nothing"}
    assert case["report"]["root_cause"] == "A missing import in systems.js."
    assert case["report"]["markdown"].startswith("# The systems page renders nothing")
    assert download.status_code == 200
    assert download.headers["content-disposition"] == f'attachment; filename="bug-report-{filed["id"]}.md"'
    text = download.text
    assert "# The systems page renders nothing" in text and "the page is blank" in text
    assert "A missing import in systems.js." in text
    # The user's own page never reads the report.
    assert as_alice.get(f"/api/admin/reviews/{filed['id']}/report.md").status_code == 403


def test_a_download_of_an_unknown_review_is_404(tmp_path, space):
    _, (_, as_boss) = _triage_clients(tmp_path, space, WorkbenchAgents(tmp_path / "work"))

    assert as_boss.get("/api/admin/reviews/nope/report.md").status_code == 404
    assert as_boss.get("/api/admin/reviews/../report.md").status_code in (403, 404)


def test_without_agents_the_download_says_so(tmp_path, space):
    desk, (_, as_boss) = _triage_clients(tmp_path, space, None)
    desk.store.add(_review("r1"), {})

    response = as_boss.get("/api/admin/reviews/r1/report.md")

    assert response.status_code == 404 and "agents" in response.json()["detail"]


# -- the one-time early-version notice on a single-user server ---------------------------
def test_the_early_notice_is_shown_once_on_a_single_user_server(tmp_path):
    from tests.test_web_ui_routes import _DummyDeployment, _DummySpace

    class Space(_DummySpace):
        """The dummy space, with what a real one has for a plain user's page."""
        user_systems = None

    desk = _desk(tmp_path)
    server = WebChatServer(
        _DummyDeployment(), SpacePool(lambda user_id: Space()), identify=_alice,
        warm_user=None, reviews=desk, trusted_hosts=("testserver",),
    )
    client = TestClient(server.app, headers=SAME_SITE)

    first = client.get("/api/chat/bootstrap").json()
    marked = client.post("/api/auth/early-notice-seen")
    second = client.get("/api/chat/bootstrap").json()

    assert first["user"]["show_early_notice"] is True and first["showEarlyNotice"] is True
    assert marked.status_code == 200 and marked.json() == {"ok": True, "show_early_notice": False}
    assert second["user"]["show_early_notice"] is False and second["showEarlyNotice"] is False
    # Kept in the reviews database, so it survives a restart of the same server.
    assert desk.store.meta(f"early_notice_seen:{ALICE.id}") is not None
