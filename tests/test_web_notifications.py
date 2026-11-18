"""What a phone needs to show a system notification: a worker and a manifest.

Chrome on Android refuses the page's own `new Notification(...)`, and an iPhone
notifies only for a web app added to the Home Screen. Both reach a notification
through the service worker served here, which is also why the page must be
installable - hence the manifest next to it.
"""

import json

import pytest
from fastapi.testclient import TestClient

from tests.test_web_accounts import Deployment
from tests.test_web_spaces import FakeSpace
from web_chat.server import WebChatServer
from web_chat.spaces import SpacePool


@pytest.fixture
def server():
    """A server without accounts: the page and its client files are public."""
    return WebChatServer(Deployment(), SpacePool(FakeSpace), warm_user=None, trusted_hosts=("testserver",))


def test_the_service_worker_is_served_from_the_root_and_never_cached(server):
    response = TestClient(server.app).get("/sw.js")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/javascript")
    # A worker of a previous deploy must not outlive it.
    assert response.headers["cache-control"] == "no-store"
    assert "notificationclick" in response.text
    assert "grid:open-chat" in response.text
    # A notification for the moments the page cannot see (web_chat.push).
    assert "addEventListener(\"push\"" in response.text


def test_the_manifest_makes_the_page_installable(server):
    response = TestClient(server.app).get("/manifest.webmanifest")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("application/manifest+json")
    manifest = json.loads(response.text)
    assert manifest["start_url"] == "/" and manifest["scope"] == "/"
    # An iPhone shows notifications only for the installed app; without
    # "standalone" there is nothing to add to the Home Screen.
    assert manifest["display"] == "standalone"
    assert any(icon["sizes"] == "any" for icon in manifest["icons"])


def test_the_chat_page_links_the_manifest(server):
    page = TestClient(server.app).get("/").text
    assert '<link rel="manifest" href="/manifest.webmanifest">' in page
    assert '<meta name="theme-color"' in page


def test_the_check_page_asks_the_browser_itself(server):
    client = TestClient(server.app)
    page = client.get("/notify-check").text
    assert "Send a test notification" in page
    assert '<script type="module" src="/static/js/notify/check.js">' in page
    assert "Web Push" in page
    # The page reaches the browser through the same two files the chat uses.
    assert client.get("/static/js/notify/check.js").status_code == 200
    assert client.get("/static/styles/notify-check.css").status_code == 200
