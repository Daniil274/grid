"""A server with accounts: sign-in, sessions over HTTP and sockets, admins, origins."""

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from tests.test_web_spaces import FakeSpace
from web_chat.accounts import passwords
from web_chat.accounts.http import COOKIE, PER_ACCOUNT_LIMIT, SessionAuth
from web_chat.accounts.service import Accounts
from web_chat.accounts.store import AccountStore
from web_chat.credentials_api import KeyRejected
from web_chat.security import OriginGuard
from web_chat.server import WebChatServer
from web_chat.spaces import SpacePool
from web_chat.vault import Cipher, Vault

PASSWORD = "correct horse battery"
SAME_SITE = {"Origin": "http://testserver"}


class Deployment:
    """The deployment of these tests: a server with accounts reads nothing of it
    until a space is built, and FakeSpace builds none."""


@pytest.fixture(autouse=True)
def cheap_hashing(monkeypatch):
    monkeypatch.setattr(passwords, "LOG2_N", 10)


@pytest.fixture
def accounts(tmp_path):
    store = AccountStore(tmp_path / "accounts.db")
    yield Accounts(store)
    store.close()


@pytest.fixture
def server(accounts):
    return WebChatServer(Deployment(), SpacePool(FakeSpace), auth=SessionAuth(accounts), warm_user=None,
                         trusted_hosts=("testserver",))


@pytest.fixture
def client(server):
    return TestClient(server.app, headers=SAME_SITE)


def signed_in(server, username, password=PASSWORD):
    """A client of *server* that signed in as *username*."""
    client = TestClient(server.app, headers=SAME_SITE)
    response = client.post("/api/auth/login", json={"username": username, "password": password})
    assert response.status_code == 200, response.text
    return client


# -- pages and sign-in -----------------------------------------------------------


def test_the_chat_page_sends_strangers_to_sign_in(client):
    response = client.get("/", follow_redirects=False)

    assert response.status_code == 303 and response.headers["location"] == "/login"
    assert client.get("/login").status_code == 200


def test_the_devices_page_is_for_signed_in_users(server, accounts):
    assert TestClient(server.app, headers=SAME_SITE).get("/devices", follow_redirects=False).headers["location"] == "/login"
    accounts.create_user("alice", PASSWORD)
    page = signed_in(server, "alice").get("/devices")
    assert page.status_code == 200 and "/static/js/devices/page.js" in page.text
    # A device signs in with a pairing code or its token, outside /api; neither is a session.
    assert TestClient(server.app).post("/node/pair", json={"code": "WRONGCODE1"}).status_code in (403, 404)


def test_signing_in_sets_a_cookie_scripts_cannot_read(server, accounts):
    accounts.create_user("alice", PASSWORD)
    client = TestClient(server.app, headers=SAME_SITE)

    response = client.post("/api/auth/login", json={"username": "alice", "password": PASSWORD})

    cookie = response.headers["set-cookie"]
    assert COOKIE in cookie and "HttpOnly" in cookie and "SameSite=lax" in cookie
    assert "Secure" not in cookie  # plain http in the test; https sets it
    assert client.get("/api/auth/me").json()["username"] == "alice"
    assert client.get("/", follow_redirects=False).status_code == 200
    assert client.get("/login", follow_redirects=False).status_code == 303


def test_a_wrong_password_is_refused_and_then_rate_limited(client, accounts):
    accounts.create_user("alice", PASSWORD)
    wrong = {"username": "alice", "password": "not the password"}

    for _ in range(PER_ACCOUNT_LIMIT):
        assert client.post("/api/auth/login", json=wrong).status_code == 401
    limited = client.post("/api/auth/login", json={"username": "alice", "password": PASSWORD})

    assert limited.status_code == 429 and int(limited.headers["retry-after"]) > 0


def test_signing_out_ends_the_session_on_the_server(server, accounts):
    accounts.create_user("alice", PASSWORD)
    client = signed_in(server, "alice")
    token = client.cookies[COOKIE]

    client.post("/api/auth/logout")

    assert accounts.user_for_session(token) is None
    assert client.get("/api/chat/conversations").status_code == 401


def test_an_invite_link_signs_the_new_user_in(client, accounts):
    code, _ = accounts.create_invite(None)

    response = client.post("/api/auth/register", json={"invite": code, "username": "carol", "password": PASSWORD})

    assert response.status_code == 201
    assert client.get("/api/auth/me").json()["username"] == "carol"
    again = client.post("/api/auth/register", json={"invite": code, "username": "dave", "password": PASSWORD})
    assert again.status_code == 400


# -- what a session opens --------------------------------------------------------


def test_the_api_refuses_requests_without_a_session(client):
    assert client.get("/api/chat/bootstrap").status_code == 401
    assert client.post("/api/chat/conversations").status_code == 401


def test_a_server_with_accounts_offers_voice_only_to_its_users(server, accounts):
    """The routes exist, behind the session; with voice off they refuse (403)."""
    accounts.create_user("alice", PASSWORD)
    alice = signed_in(server, "alice")
    stranger = TestClient(server.app, headers=SAME_SITE)

    assert server.voice is not None
    # No session, no speech.
    assert stranger.get("/api/voice/status").status_code == 401
    assert stranger.post("/api/voice/decide", json={}).status_code == 401
    # Signed in, the routes answer: the test deployment has no voice config, so
    # speech is off rather than missing.
    status = alice.get("/api/voice/status")
    assert status.status_code == 200
    assert status.json()["enabled"] is False
    refused = alice.post("/api/voice/transcribe", content=b"RIFF", headers={"content-type": "audio/wav"})
    assert refused.status_code == 403
    assert "disabled" in refused.json()["detail"].lower()


def test_each_user_sees_only_their_own_conversations(server, accounts):
    accounts.create_user("alice", PASSWORD)
    accounts.create_user("bob", PASSWORD)
    alice, bob = signed_in(server, "alice"), signed_in(server, "bob")

    chat = alice.post("/api/chat/conversations").json()["id"]

    assert [row["id"] for row in alice.get("/api/chat/conversations").json()] == [chat]
    assert bob.get("/api/chat/conversations").json() == []
    assert bob.get(f"/api/chat/conversations/{chat}").status_code == 404
    assert bob.patch(f"/api/chat/conversations/{chat}", json={"title": "mine"}).status_code == 404


def test_a_chat_socket_needs_a_session(server, accounts):
    accounts.create_user("alice", PASSWORD)
    stranger = TestClient(server.app, headers=SAME_SITE)

    with pytest.raises(WebSocketDisconnect) as refused:
        with stranger.websocket_connect("/api/chat/ws/ctx"):
            pass
    assert refused.value.code == 1008

    alice = signed_in(server, "alice")
    with alice.websocket_connect("/api/chat/ws/ctx") as socket:
        socket.send_json({"action": "attach"})
        assert socket.receive_json()["type"] == "done"


def test_a_signed_in_user_is_not_an_admin(server, accounts):
    accounts.create_user("alice", PASSWORD)
    alice = signed_in(server, "alice")

    assert alice.get("/api/admin/users").status_code == 403
    assert alice.post("/api/admin/invites", json={}).status_code == 403
    # Configuration is open to accounts now (their own version of a system);
    # this test server has no system to offer them, so there is nothing to open.
    assert alice.get("/api/settings").status_code == 404
    assert alice.put("/api/settings/yaml", json={"yaml_content": "x: 1"}).status_code == 404


def test_an_admin_invites_and_disables_users(server, accounts):
    accounts.create_user("root", PASSWORD, role="admin")
    alice_user = accounts.create_user("alice", PASSWORD)
    root, alice = signed_in(server, "root"), signed_in(server, "alice")

    invite = root.post("/api/admin/invites", json={"role": "user", "days": 1, "note": "for carol"}).json()
    assert invite["code"] and invite["note"] == "for carol"
    assert "code" not in root.get("/api/admin/invites").json()[0]

    assert root.patch(f"/api/admin/users/{alice_user.id}", json={"disabled": True}).status_code == 200
    assert alice.get("/api/chat/conversations").status_code == 401
    assert root.patch(f"/api/admin/users/{root.get('/api/auth/me').json()['id']}", json={"disabled": True}).status_code == 400


def test_a_user_reads_their_own_token_usage(server, accounts):
    alice_user = accounts.create_user("alice", PASSWORD)
    alice = signed_in(server, "alice")
    accounts.count_turn(alice_user.id, 10)
    accounts.count_tokens(alice_user.id, 300, 200)

    usage = alice.get("/api/auth/usage").json()

    assert usage["today"] == {"turns": 1, "tokens_in": 300, "tokens_out": 200}
    assert usage["total"] == {"turns": 1, "tokens_in": 300, "tokens_out": 200}


def test_the_admin_sees_each_users_tokens_of_the_day(server, accounts):
    accounts.create_user("root", PASSWORD, role="admin")
    alice_user = accounts.create_user("alice", PASSWORD)
    root = signed_in(server, "root")
    accounts.count_turn(alice_user.id, 10)
    accounts.count_tokens(alice_user.id, 40, 60)

    listed = {user["username"]: user for user in root.get("/api/admin/users").json()}
    assert listed["alice"]["turns_today"] == 1
    assert listed["alice"]["tokens_today"] == 100


def test_a_password_change_keeps_this_session_and_ends_the_others(server, accounts):
    accounts.create_user("alice", PASSWORD)
    here, elsewhere = signed_in(server, "alice"), signed_in(server, "alice")

    response = here.post("/api/auth/password", json={"current": PASSWORD, "new": "a new long password"})

    assert response.status_code == 200
    assert here.get("/api/auth/me").status_code == 200
    assert elsewhere.get("/api/auth/me").status_code == 401


# -- origins ---------------------------------------------------------------------


def test_another_site_cannot_act_with_the_users_cookie(server, accounts):
    accounts.create_user("alice", PASSWORD)
    alice = signed_in(server, "alice")

    forged = alice.post("/api/chat/conversations", headers={"Origin": "https://evil.example"})
    read = alice.get("/api/chat/conversations", headers={"Origin": "https://evil.example"})

    assert forged.status_code == 403
    assert read.status_code == 200  # reading changes nothing; CORS keeps the answer from the other site
    with pytest.raises(WebSocketDisconnect):
        with alice.websocket_connect("/api/chat/ws/ctx", headers={"Origin": "https://evil.example"}):
            pass


class Connection:
    def __init__(self, method="POST", kind="http", host="chat.local:8000", **headers):
        self.scope = {"type": kind, "method": method}
        headers.setdefault("host", host)
        self.headers = {key.replace("_", "-"): value for key, value in headers.items()}


@pytest.mark.parametrize(
    "connection, allowed",
    [
        (Connection(method="GET"), True),
        (Connection(origin="http://chat.local:8000", host="chat.local:8000"), True),
        (Connection(origin="HTTP://Chat.Local:8000", host="chat.local:8000"), True),
        (Connection(origin="http://chat.local:9000", host="chat.local:8000"), False),
        (Connection(origin="null", host="chat.local:8000"), False),
        (Connection(host="chat.local:8000", sec_fetch_site="same-origin"), True),
        (Connection(host="chat.local:8000", sec_fetch_site="cross-site"), False),
        (Connection(host="chat.local:8000"), False),
        (Connection(kind="websocket", origin="http://chat.local:8000", host="chat.local:8000"), True),
        (Connection(kind="websocket", origin="https://evil.example", host="chat.local:8000"), False),
        (Connection(origin="https://chat.example.com", host="127.0.0.1:8000"), True),
    ],
)
def test_the_origin_guard(connection, allowed):
    guard = OriginGuard(["https://chat.example.com/"], trusted_hosts=("chat.local:8000",))

    assert guard.allows(connection) is allowed


# -- action reviews --------------------------------------------------------------


class ReviewingSpace(FakeSpace):
    """A fake space whose policy gate holds one pending review."""

    def __init__(self, user_id):
        super().__init__(user_id)
        self.reviews = {f"review-{user_id}": {"approval_id": f"review-{user_id}", "tool": "bash_tool", "created_at": 1}}
        self.resolved = []

    def pending_action_reviews(self):
        return list(self.reviews.values())

    def resolve_action_review(self, approval_id, *, approve):
        if self.reviews.pop(approval_id, None) is None:
            return False
        self.resolved.append((approval_id, approve))
        return True


def test_admins_review_the_actions_of_every_users_agents(accounts):
    accounts.create_user("root", PASSWORD, role="admin")
    alice = accounts.create_user("alice", PASSWORD)
    spaces = {}
    pool = SpacePool(lambda user_id: spaces.setdefault(user_id, ReviewingSpace(user_id)))
    server = WebChatServer(Deployment(), pool, auth=SessionAuth(accounts), warm_user=None, trusted_hosts=("testserver",))
    alice_client = signed_in(server, "alice")
    alice_client.get("/api/chat/conversations")  # alice's space is loaded
    root = signed_in(server, "root")

    assert alice_client.get("/api/action-policy/reviews").status_code == 403
    pending = root.get("/api/action-policy/reviews").json()
    assert {(review["username"], review["tool"]) for review in pending} == {("root", "bash_tool"), ("alice", "bash_tool")}

    decided = root.post(f"/api/action-policy/reviews/review-{alice.id}", json={"decision": "deny"})

    assert decided.status_code == 200
    assert spaces[alice.id].resolved == [(f"review-{alice.id}", False)]
    assert root.post("/api/action-policy/reviews/missing", json={"decision": "approve"}).status_code == 404


def test_every_response_carries_the_security_headers(client):
    from web_chat.server import SECURITY_HEADERS

    for response in (client.get("/login"), client.get("/api/chat/bootstrap"), client.get("/static/styles/auth.css")):
        for name, value in SECURITY_HEADERS.items():
            assert response.headers[name] == value


def test_the_admin_drawer_carries_performance_and_regressions(server, accounts):
    """The Server card's second half: the assets the page loads for it are all served."""
    accounts.create_user("root", PASSWORD, role="admin")
    root = signed_in(server, "root")

    html = root.get("/").text
    for marker in ('id="admin-perf"', "card adminPerf", "styles/perf.css"):
        assert marker in html, marker

    script = root.get("/static/js/accounts/perf.js")
    styles = root.get("/static/styles/perf.css")
    admin_js = root.get("/static/js/accounts/admin.js")
    api_client = root.get("/static/js/net/api.js")

    assert script.status_code == 200 and "class PerfPanel" in script.text
    assert styles.status_code == 200 and ".adminPerf__pill" in styles.text
    # The drawer starts and stops the panel with itself.
    assert "this.perf.start()" in admin_js.text and "this.perf.stop()" in admin_js.text
    for name in ("adminPerf", "trimServerMemory", "/api/admin/perf"):
        assert name in api_client.text, name


def test_a_space_whose_container_cannot_start_is_refused(accounts):
    from web_chat.space import IsolationUnavailable

    def build(user_id):
        raise IsolationUnavailable("The workspace container could not be started.")

    accounts.create_user("alice", PASSWORD)
    server = WebChatServer(Deployment(), SpacePool(build), auth=SessionAuth(accounts), warm_user=None, trusted_hosts=("testserver",))
    alice = signed_in(server, "alice")

    refused = alice.get("/api/chat/conversations")

    assert refused.status_code == 503 and "container" in refused.json()["detail"]
    with pytest.raises(WebSocketDisconnect) as closed:
        with alice.websocket_connect("/api/chat/ws/ctx"):
            pass
    assert closed.value.code == 1008


def test_only_signed_in_admins_get_the_review_page(accounts, tmp_path):
    from schemas.schemas import ReviewPolicy
    from web_chat.review.desk import ReviewDesk
    from web_chat.review.store import ReviewStore

    desk = ReviewDesk(ReviewStore(tmp_path / "reviews"), ReviewPolicy)
    server = WebChatServer(Deployment(), SpacePool(FakeSpace), auth=SessionAuth(accounts), warm_user=None, reviews=desk,
                           trusted_hosts=("testserver",))
    accounts.create_user("alice", PASSWORD)
    accounts.create_user("boss", PASSWORD, role="admin")

    stranger = TestClient(server.app, headers=SAME_SITE).get("/admin/review", follow_redirects=False)
    user = signed_in(server, "alice").get("/admin/review", follow_redirects=False)
    admin = signed_in(server, "boss").get("/admin/review", follow_redirects=False)

    assert stranger.status_code == 303 and stranger.headers["location"] == "/login"
    assert user.status_code == 303 and user.headers["location"] == "/"
    assert admin.status_code == 200
    assert signed_in(server, "alice").get("/api/admin/reviews").status_code == 403


# -- invites that carry a provider key -------------------------------------------

KEY = "sk-or-v1-abcdefghijklmnop"


@pytest.fixture
def keyed(tmp_path):
    """Accounts with a vault, and a server over them that may check keys online."""
    from types import SimpleNamespace

    store = AccountStore(tmp_path / "keyed.db")
    vault = Vault(store, Cipher([Cipher.new_key()]))
    accounts = Accounts(store, vault=vault)
    accounts.create_user("root", PASSWORD, role="admin")
    accounts.create_user("alice", PASSWORD)

    def server_with(verify_key=None):
        return WebChatServer(Deployment(), SpacePool(FakeSpace), auth=SessionAuth(accounts, verify_key=verify_key),
                             warm_user=None, trusted_hosts=("testserver",))

    yield SimpleNamespace(accounts=accounts, vault=vault, server_with=server_with)
    store.close()


def test_the_providers_a_key_may_be_for_are_listed_for_admins_only(keyed):
    server = keyed.server_with()

    kinds = signed_in(server, "root").get("/api/admin/credential-kinds").json()["kinds"]

    assert kinds["openrouter"] == "OpenRouter" and kinds["openai"] == "OpenAI API"
    assert "chatgpt" not in kinds  # a subscription is signed in to, not pasted as a key
    assert signed_in(server, "alice").get("/api/admin/credential-kinds").status_code == 403


def test_an_invite_with_a_key_is_created_offline_and_fills_the_new_users_vault(keyed):
    server = keyed.server_with()  # no verifier: the key is sealed unchecked
    root = signed_in(server, "root")

    created = root.post("/api/admin/invites", json={
        "role": "user", "days": 1, "credential_kind": "openrouter", "credential_secret": KEY,
    })

    assert created.status_code == 201, created.text
    body = created.json()
    assert (body["credential_kind"], body["credential_hint"]) == ("openrouter", "OpenRouter · …mnop")
    assert body["credential_note"] == ""
    assert KEY not in created.text
    listed = root.get("/api/admin/invites").json()[0]
    assert (listed["credential_kind"], listed["credential_hint"]) == ("openrouter", "OpenRouter · …mnop")
    assert "code" not in listed and "credential_secret" not in listed

    newcomer = TestClient(server.app, headers=SAME_SITE)
    joined = newcomer.post("/api/auth/register",
                           json={"invite": body["code"], "username": "carol", "password": PASSWORD})

    assert joined.status_code == 201
    carol = keyed.accounts.find_user("carol")
    assert keyed.vault.has(carol.id, "openrouter")
    assert keyed.accounts.invites()[0].credential_hint == "OpenRouter · …mnop"  # still no secret to read


def test_a_key_the_provider_accepts_is_reported_as_checked(keyed):
    seen = []

    async def accepts(kind, secret):
        seen.append((kind, secret))

    root = signed_in(keyed.server_with(verify_key=accepts), "root")
    created = root.post("/api/admin/invites", json={"credential_kind": "openrouter", "credential_secret": KEY})

    assert created.status_code == 201
    assert created.json()["credential_note"] == "the key works"
    assert seen == [("openrouter", KEY)]


def test_a_key_the_provider_refuses_creates_no_invite(keyed):
    async def rejects(kind, secret):
        raise KeyRejected("OpenRouter did not accept this key.")

    root = signed_in(keyed.server_with(verify_key=rejects), "root")
    refused = root.post("/api/admin/invites", json={"credential_kind": "openrouter", "credential_secret": KEY})

    assert refused.status_code == 400 and "did not accept" in refused.json()["detail"]
    assert root.get("/api/admin/invites").json() == []


def test_a_provider_that_cannot_be_reached_still_leaves_a_working_invite(keyed):
    async def unreachable(kind, secret):
        raise ConnectionError("no route to host")

    root = signed_in(keyed.server_with(verify_key=unreachable), "root")
    created = root.post("/api/admin/invites", json={"credential_kind": "openrouter", "credential_secret": KEY})

    assert created.status_code == 201
    assert created.json()["credential_note"].startswith("the key was not checked")


@pytest.mark.parametrize(
    "payload, said",
    [
        ({"credential_kind": "openrouter"}, "both"),
        ({"credential_secret": KEY}, "both"),
        ({"credential_kind": "no-such-provider", "credential_secret": KEY}, "Unknown provider"),
    ],
)
def test_an_invite_key_needs_a_known_provider_and_the_key_itself(keyed, payload, said):
    root = signed_in(keyed.server_with(), "root")

    refused = root.post("/api/admin/invites", json=payload)

    assert refused.status_code == 400 and said in refused.json()["detail"]
    assert root.get("/api/admin/invites").json() == []


# -- the one-time early-version notice ------------------------------------------------
def _bootstrap_server(accounts):
    """A server with *accounts* and a space a plain user's page can boot from."""
    from tests.test_web_ui_routes import _DummyDeployment, _DummySpace

    class Space(_DummySpace):
        """The dummy space, with what a real one has for a plain user's page."""
        user_systems = None

    return WebChatServer(
        _DummyDeployment(), SpacePool(lambda user_id: Space()), auth=SessionAuth(accounts),
        warm_user=None, trusted_hosts=("testserver",),
    )


def test_the_early_notice_is_shown_once_per_user(accounts):
    accounts.create_user("alice", PASSWORD)
    server = _bootstrap_server(accounts)
    client = signed_in(server, "alice")
    user = accounts.find_user("alice")

    first = client.get("/api/chat/bootstrap").json()
    marked = client.post("/api/auth/early-notice-seen")
    again = client.post("/api/auth/early-notice-seen")
    second = client.get("/api/chat/bootstrap").json()

    assert first["user"]["show_early_notice"] is True and first["showEarlyNotice"] is True
    assert marked.status_code == 200 and marked.json() == {"ok": True, "show_early_notice": False}
    assert again.status_code == 200
    assert second["user"]["show_early_notice"] is False and second["showEarlyNotice"] is False
    assert accounts.store.early_notice_seen(user.id) is True


def test_each_user_has_their_own_notice(accounts):
    accounts.create_user("alice", PASSWORD)
    accounts.create_user("bob", PASSWORD)
    server = _bootstrap_server(accounts)
    alice = signed_in(server, "alice")
    bob = signed_in(server, "bob")

    alice.post("/api/auth/early-notice-seen")

    assert alice.get("/api/chat/bootstrap").json()["user"]["show_early_notice"] is False
    assert bob.get("/api/chat/bootstrap").json()["user"]["show_early_notice"] is True


def test_a_stranger_cannot_record_the_notice(client):
    assert client.post("/api/auth/early-notice-seen").status_code == 401


def test_an_account_from_before_the_notice_sees_it_once(tmp_path):
    """The migration leaves every existing user's column null: they see it too."""
    import sqlite3

    from web_chat.accounts.store import MIGRATIONS

    path = tmp_path / "accounts.db"
    old = sqlite3.connect(path)
    for script in MIGRATIONS[:6]:
        for statement in filter(str.strip, script.split(";")):
            old.execute(statement)
    old.execute("PRAGMA user_version = 6")
    old.execute("INSERT INTO users VALUES ('u1', 'olduser', 'h', 'user', 0, 1.0, '')")
    old.commit()
    old.close()

    store = AccountStore(path)
    service = Accounts(store)

    assert service.user("u1") is not None
    assert service.early_notice_seen("u1") is False
    assert store.mark_early_notice_seen("u1", 10.0) is True
    assert service.early_notice_seen("u1") is True
    # Recorded once: a second call changes nothing and says so.
    assert store.mark_early_notice_seen("u1", 20.0) is False
    store.close()
