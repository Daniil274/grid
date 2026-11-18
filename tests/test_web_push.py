"""Web Push: the notification a phone gets while Grid's page is asleep.

A page can show a system notification only while it runs, and a phone freezes
it as soon as the browser goes to the background. So the notification starts on
the server: the browser hands it a subscription, the server signs a message with
the deployment's VAPID key, and the service worker shows what arrives. These
tests cover the pieces on this side of the wire - the keys, who is subscribed,
what a notification says and who it is dropped for - without a push service.
"""

from __future__ import annotations

import json
import time

import pytest
from fastapi.testclient import TestClient

from tests.test_web_accounts import Deployment
from tests.test_web_spaces import FakeSpace
from web_chat import push
from web_chat.server import WebChatServer
from web_chat.spaces import SpacePool


# -- keys -------------------------------------------------------------------


def test_the_vapid_keys_are_made_once_and_kept(tmp_path):
    path = tmp_path / "push" / "vapid.json"
    made = push.load_vapid_keys(path)
    assert made == push.load_vapid_keys(path)
    # 0600: the private half signs for every device of this deployment.
    assert oct(path.stat().st_mode & 0o777) == "0o600"


def test_the_public_key_is_the_uncompressed_point_a_browser_subscribes_with(tmp_path):
    import base64

    keys = push.load_vapid_keys(tmp_path / "vapid.json")
    point = base64.urlsafe_b64decode(keys.public + "=" * (-len(keys.public) % 4))
    assert len(point) == 65 and point[0] == 4
    assert keys.private.startswith("-----BEGIN PRIVATE KEY-----")


# -- who is subscribed ------------------------------------------------------


def test_a_subscription_is_kept_once_per_endpoint(tmp_path):
    store = push.PushStore(tmp_path / "user_default_user.json")
    assert store.add({"endpoint": "https://push.example/e1", "keys": {"p256dh": "k", "auth": "a"}})
    assert store.add({"endpoint": "https://push.example/e1", "keys": {"p256dh": "k2"}})
    store.add({"endpoint": "https://push.example/e2"})
    assert [item["endpoint"] for item in store.all()] == ["https://push.example/e1", "https://push.example/e2"]
    assert store.all()[0]["keys"] == {"p256dh": "k2"}  # the newest keys win
    assert len(store) == 2

    assert store.remove("https://push.example/e1")
    assert not store.remove("https://push.example/e1")
    assert [item["endpoint"] for item in store.all()] == ["https://push.example/e2"]
    # A file, not a memory: a restart keeps every phone subscribed.
    assert json.loads((tmp_path / "user_default_user.json").read_text())["subscriptions"][0]["endpoint"].endswith("/e2")


def test_a_subscription_without_an_endpoint_is_refused(tmp_path):
    store = push.PushStore(tmp_path / "subs.json")
    assert not store.add({"keys": {}})
    assert not store.add({})
    assert len(store) == 0


# -- what a notification says -----------------------------------------------


def test_an_answer_notification_carries_the_chat_and_its_first_line():
    message = push.answer_message(
        context_id="chat-a", title="Fixing the tests", text="Done.\n\n  Three   files moved.", agent="coder", stamp=1000.0
    )
    assert message["type"] == "answer"
    assert message["title"] == "The agent has answered"
    assert message["body"] == "Fixing the tests: Done. Three files moved."
    assert message["contextId"] == "chat-a"
    assert message["tag"] == "answer-chat-a-1000000"


def test_every_answer_gets_its_own_tag():
    first = push.answer_message(context_id="chat-a", title="Chat", text="One.", stamp=1.0)
    second = push.answer_message(context_id="chat-a", title="Chat", text="Two.", stamp=2.0)
    # One tag per chat would make the browser replace the old notification
    # silently: no banner, no sound - the bug that looked like "phone is mute".
    assert first["tag"] != second["tag"]


def test_an_empty_answer_still_says_something():
    message = push.answer_message(context_id="chat-a", title="", text="", agent="coder")
    assert message["body"] == "“New chat · coder” finished; open the chat to read it."


def test_a_held_call_names_the_chat_and_the_tool():
    message = push.approval_message(context_id="chat-a", title="Fixing", tool="bash_tool", approval_id="r1")
    assert message["type"] == "approval"
    assert message["body"] == "Fixing: bash_tool"
    assert message["tag"] == "approval-r1"
    assert message["sticky"] is True  # it waits for an answer


# -- sending ----------------------------------------------------------------


def test_a_notification_reaches_every_browser_of_the_user(tmp_path):
    store = push.PushStore(tmp_path / "subs.json")
    store.add({"endpoint": "https://push.example/e1"})
    store.add({"endpoint": "https://push.example/e2"})
    sent = []
    sender = push.PushSender(store, push.load_vapid_keys(tmp_path / "vapid.json"),
                             send=lambda subscription, data, keys: sent.append((subscription["endpoint"], json.loads(data))))
    assert sender.notify(push.answer_message(context_id="chat-a", title="Chat", text="Done.")) == 2
    assert [endpoint for endpoint, _ in sent] == ["https://push.example/e1", "https://push.example/e2"]
    assert sent[0][1]["contextId"] == "chat-a"


def test_a_dead_subscription_is_dropped_and_the_others_still_get_it(tmp_path):
    class Gone(Exception):
        response = type("Response", (), {"status_code": 410})()

    store = push.PushStore(tmp_path / "subs.json")
    store.add({"endpoint": "https://push.example/gone"})
    store.add({"endpoint": "https://push.example/live"})

    def send(subscription, data, keys):
        if subscription["endpoint"].endswith("/gone"):
            raise Gone("410")

    sender = push.PushSender(store, push.load_vapid_keys(tmp_path / "vapid.json"), send=send)
    assert sender.notify({"type": "answer"}) == 1
    # A phone that was wiped is forgotten; a working one is not.
    assert [item["endpoint"] for item in store.all()] == ["https://push.example/live"]


def test_a_push_service_that_fails_for_a_moment_keeps_the_subscription(tmp_path):
    store = push.PushStore(tmp_path / "subs.json")
    store.add({"endpoint": "https://push.example/e1"})

    def send(subscription, data, keys):
        raise RuntimeError("connection reset")

    sender = push.PushSender(store, push.load_vapid_keys(tmp_path / "vapid.json"), send=send)
    assert sender.notify({"type": "answer"}) == 0
    assert len(store) == 1


def test_a_user_without_browsers_is_told_nothing(tmp_path):
    sender = push.sender_for(tmp_path, "default_user", send=lambda *args: pytest.fail("sent"))
    assert sender.notify({"type": "answer"}) == 0


# -- the page's side of it: routes ------------------------------------------


class PushSpace(FakeSpace):
    """A space whose push sends are recorded instead of sent."""

    directory = None
    sent = []

    @property
    def push(self):
        sender = push.sender_for(self.directory, self.user_id, send=lambda *args: PushSpace.sent.append(args))
        return sender


@pytest.fixture
def client(tmp_path):
    PushSpace.directory = tmp_path
    PushSpace.sent = []
    server = WebChatServer(Deployment(), SpacePool(PushSpace), warm_user=None, trusted_hosts=("testserver",))
    # A changing request comes from the app's own pages (web_chat.security).
    return TestClient(server.app, headers={"Origin": "http://testserver"})


def test_the_page_asks_for_the_key_it_subscribes_with(client):
    response = client.get("/api/push/public-key")
    assert response.status_code == 200
    assert len(response.json()["public_key"]) > 80


def test_a_browser_subscribes_and_is_forgotten_again(client):
    subscription = {"endpoint": "https://push.example/e1", "keys": {"p256dh": "k", "auth": "a"}}
    assert client.post("/api/push/subscribe", json={"subscription": subscription}).json()["subscriptions"] == 1
    # Asked again by the same browser: one record, never two.
    assert client.post("/api/push/subscribe", json={"subscription": subscription}).json()["subscriptions"] == 1
    assert client.request("DELETE", "/api/push/subscribe", json={"endpoint": subscription["endpoint"]}).json()["removed"] is True
    assert client.request("DELETE", "/api/push/subscribe", json={"endpoint": subscription["endpoint"]}).json()["removed"] is False


def test_a_subscription_needs_an_endpoint(client):
    assert client.post("/api/push/subscribe", json={"subscription": {"keys": {}}}).status_code == 400


# -- what the server tells, and when ----------------------------------------


def test_a_turn_that_ended_with_an_answer_is_announced():
    from web_chat.session import ChatSession

    told = []

    class Space:
        def notify_answer(self, context_id, text, agent):
            told.append((context_id, text, agent))

    class Session:
        context_id = "chat-a"
        space = Space()

        def _routed_agent(self):
            return "coder"

    class Turn:
        outcome = "answered"
        answer_text = "Done."

    ChatSession._announce_answer(Session(), Turn())
    assert told == [("chat-a", "Done.", "coder")]


@pytest.mark.parametrize("outcome", ["error", "stopped", "interrupted", None])
def test_a_turn_that_stored_no_answer_says_nothing(outcome):
    from web_chat.session import ChatSession

    told = []

    class Space:
        def notify_answer(self, *args):
            told.append(args)

    class Session:
        context_id = "chat-a"
        space = Space()

        def _routed_agent(self):
            return ""

    class Turn:
        answer_text = ""

    Turn.outcome = outcome
    ChatSession._announce_answer(Session(), Turn())
    assert told == []


def test_a_phone_that_cannot_be_told_does_not_spoil_the_turn():
    from web_chat.session import ChatSession

    class Space:
        def notify_answer(self, *args):
            raise RuntimeError("push service down")

    class Session:
        context_id = "chat-a"
        space = Space()

        def _routed_agent(self):
            return ""

    class Turn:
        outcome = "answered"
        answer_text = "Done."

    ChatSession._announce_answer(Session(), Turn())  # no exception
