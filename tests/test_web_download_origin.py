"""The optional speed origin the files page may carry, and its off switch.

What is tested here is the deployment's half of the download origin: the value
is an administrator's, only a bare ``https`` origin is accepted, and with no
value the files page is exactly the page that shipped (the ordinary download).
The client half - reading the tag and never moving anything but the download
route - is ``tests/web_chat_download_origin.test.mjs``.
"""

import pytest
from fastapi.testclient import TestClient
from types import SimpleNamespace

from web_chat import download_origin
from web_chat.download_origin import ENV_VAR, META_NAME, meta_tag, origin_from, with_meta
from web_chat.server import WebChatServer
from web_chat.spaces import SpacePool

#: What the chat's own pages send with a request that changes something.
SAME_SITE = {"Origin": "http://testserver"}


def _client():
    """A server with no accounts: the files page is the shell anyone sees."""
    server = WebChatServer(
        SimpleNamespace(voice_enabled=lambda: False),
        SpacePool(lambda user_id: None),
        warm_user=None,
        trusted_hosts=("testserver",),
    )
    return TestClient(server.app, headers=SAME_SITE)


def _tag_line(html):
    return [line for line in html.splitlines() if META_NAME in line]


# -- the value ---------------------------------------------------------------

@pytest.mark.parametrize(
    "value, expected",
    [
        ("https://geocrs.ru:18443", "https://geocrs.ru:18443"),
        ("https://geocrs.ru", "https://geocrs.ru"),
        ("https://geocrs.ru:18443/", "https://geocrs.ru:18443"),
        ("https://[::1]:18443", "https://[::1]:18443"),
        ("  https://geocrs.ru:18443  ", "https://geocrs.ru:18443"),
        ("", ""),
        (None, ""),
        ("geocrs.ru:18443", ""),
        ("http://geocrs.ru:18443", ""),  # the mode is https only
        ("https://geocrs.ru:18443/files", ""),  # a path is not an origin
        ("https://geocrs.ru:18443?context=x", ""),
        ("https://geocrs.ru:18443#top", ""),
        ("https://user:pass@geocrs.ru:18443", ""),
        ("https://geocrs.ru:99999", ""),
        ("https://geocrs.ru:0", ""),
        ("https:///nohost", ""),
        ("https://a b:18443", ""),
        ("ftp://geocrs.ru", ""),
    ],
)
def test_only_a_bare_https_origin_is_accepted(value, expected):
    assert origin_from(value) == expected


def test_the_meta_is_written_only_when_the_deployment_set_a_value():
    assert meta_tag({}) == ""
    assert meta_tag({ENV_VAR: ""}) == ""
    assert meta_tag({ENV_VAR: "http://geocrs.ru:18443"}) == ""
    assert meta_tag({ENV_VAR: "https://geocrs.ru:18443"}) == (
        f'<meta name="{META_NAME}" content="https://geocrs.ru:18443">'
    )


def test_the_meta_goes_into_the_head_and_nothing_else_changes():
    page = "<html>\n<head>\n<title>x</title>\n</head>\n<body>y</body>\n</html>\n"
    meta = meta_tag({ENV_VAR: "https://geocrs.ru:18443"})
    assert with_meta(page, "") == page
    assert page.replace("\n</head>", f"\n{meta}\n</head>") == with_meta(page, meta)
    # a document with no head is left alone rather than guessed at
    assert with_meta("<html><body>y</body></html>", meta) == "<html><body>y</body></html>"


# -- the page -----------------------------------------------------------------

def test_the_files_page_carries_the_origin_and_no_other_page_does(monkeypatch):
    monkeypatch.setenv(ENV_VAR, "https://geocrs.ru:18443")
    client = _client()

    files = client.get("/files")
    index = client.get("/")

    assert files.status_code == 200 and index.status_code == 200
    assert _tag_line(files.text) == [
        f'<meta name="{META_NAME}" content="https://geocrs.ru:18443">'
    ]
    assert files.text.index(META_NAME) < files.text.index("</head>")
    assert META_NAME not in index.text


def test_with_the_mode_off_the_page_is_the_one_that_shipped(monkeypatch):
    monkeypatch.delenv(ENV_VAR, raising=False)
    off = _client().get("/files").text
    assert META_NAME not in off

    monkeypatch.setenv(ENV_VAR, "https://geocrs.ru:18443")
    on = _client().get("/files").text
    # The only difference the whole feature makes to the page is that one tag.
    assert on.replace(
        f'<meta name="{META_NAME}" content="https://geocrs.ru:18443">\n', ""
    ) == off


def test_a_refused_value_leaves_the_page_alone(monkeypatch):
    for bad in ("geocrs.ru:18443", "http://geocrs.ru:18443", "https://geocrs.ru:18443/x"):
        monkeypatch.setenv(ENV_VAR, bad)
        assert META_NAME not in _client().get("/files").text, bad


def test_the_module_exposes_its_names():
    # the client's constant and the server's agree: one string, two files
    assert download_origin.META_NAME == META_NAME == "grid-download-origin"
    assert download_origin.ENV_VAR == ENV_VAR == "GRID_DOWNLOAD_ORIGIN"
