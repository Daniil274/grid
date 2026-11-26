"""A chat as a file and as a published page (web_chat.export, web_chat.shares).

The writers must not need a server: a stored conversation view is the only
input. The share store is where privacy is decided - a copy is written once,
a link never reads the live chat, and revoking it removes the copy.
"""

from __future__ import annotations

import io
import json
import zipfile

import pytest

from schemas.schemas import ContextMessage
from web_chat import export
from web_chat.export import (
    CodeBlock,
    Heading,
    ListBlock,
    Table,
    document_docx,
    document_html,
    document_markdown,
    document_of,
    document_pdf,
    parse_markdown,
    snapshot_of,
)
from web_chat.public_share import missing_page, share_page
from web_chat.shares import ShareStore


def message(role: str, text: str, **metadata) -> ContextMessage:
    return ContextMessage(
        role=role,
        content=text,
        timestamp=metadata.pop("timestamp", "2026-11-17T10:00:00"),
        metadata={"message_id": f"m{abs(hash(text)) % 10000}", **metadata},
    )


def conversation(*messages: ContextMessage, title: str = "A chat") -> dict:
    return {
        "id": "ctx-1",
        "messages": list(messages),
        "metadata": {"title": title, "agent_key": "coder"},
        "updated_at": "2026-11-17T10:00:00",
    }


# -- the document -----------------------------------------------------------


def test_document_keeps_the_conversation_and_leaves_the_working_record_out() -> None:
    view = conversation(
        message("user", "Solve it"),
        message("assistant", "Done", kind="tool_result"),
        message("assistant", "The answer", duration_ms=1200),
        message("assistant", "", metadata={"type": "compaction", "tokens_before": 10}),
        message("system", "system instruction"),
    )
    document = document_of(view)
    assert [item.role for item in document.messages] == ["user", "assistant"]
    assert [item.text for item in document.messages] == ["Solve it", "The answer"]
    assert document.title == "A chat"


def test_markdown_export_has_both_sides_and_the_title() -> None:
    document = document_of(conversation(message("user", "Hello"), message("assistant", "**Hi**")))
    text = document_markdown(document)
    assert text.startswith("# A chat")
    assert "## You" in text and "Hello" in text
    assert "## Grid" in text and "**Hi**" in text


# -- the Markdown reader ----------------------------------------------------


def test_parser_reads_nested_lists_and_a_table() -> None:
    blocks = parse_markdown(
        "# Heading\n\n- one\n- two\n  - nested\n\n| a | b |\n|---|---|\n| 1 | 2 |\n\n```py\nprint(1)\n```"
    )
    kinds = [type(block) for block in blocks]
    assert Heading in kinds
    listing = next(block for block in blocks if isinstance(block, ListBlock))
    assert len(listing.items) == 2
    assert any(isinstance(part, ListBlock) for part in listing.items[1])
    table = next(block for block in blocks if isinstance(block, Table))
    assert len(table.rows) == 1
    code = next(block for block in blocks if isinstance(block, CodeBlock))
    assert code.language == "py" and "print(1)" in code.text


def test_html_escapes_markup_and_refuses_unsafe_links() -> None:
    document = document_of(
        conversation(
            message("assistant", "<script>alert(1)</script> [x](javascript:alert(1)) [y](https://example.com)")
        )
    )
    page = document_html(document)
    assert "<script>" not in page
    assert "&lt;script&gt;" in page
    assert 'href="javascript:' not in page
    assert 'href="https://example.com"' in page


# -- the files --------------------------------------------------------------


def test_docx_is_a_word_archive_with_the_text() -> None:
    document = document_of(conversation(message("user", "Привет"), message("assistant", "Ответ")))
    data = document_docx(document)
    archive = zipfile.ZipFile(io.BytesIO(data))
    assert "word/document.xml" in archive.namelist()
    xml = archive.read("word/document.xml").decode("utf-8")
    assert "Привет" in xml and "Ответ" in xml


def test_pdf_is_a_pdf_and_carries_the_title() -> None:
    document = document_of(conversation(message("user", "Hello"), title="Report"))
    data = document_pdf(document)
    assert data.startswith(b"%PDF-")
    assert len(data) > 1000
    # The title is written through the Unicode font; the file is still a PDF
    # even on a machine without one (ReportLab falls back to its base fonts).
    assert b"/Title" in data


# -- sharing ----------------------------------------------------------------


def test_share_is_a_snapshot_refreshed_only_on_request(tmp_path) -> None:
    store = ShareStore(tmp_path / "shares")
    view = conversation(message("user", "First"))
    _, snapshot = snapshot_of(view)
    share = store.publish("user-1", "ctx-1", snapshot)
    assert share.path == f"/s/{share.token}"

    view["messages"].append(message("assistant", "Second"))
    _, newer = snapshot_of(view)
    # Publishing again without refresh is the same link and the same copy.
    again = store.publish("user-1", "ctx-1", newer)
    assert again.token == share.token
    assert store.get(share.token).document["messages"][-1]["content"] == "First"

    refreshed = store.publish("user-1", "ctx-1", newer, refresh=True)
    assert refreshed.token == share.token
    assert store.get(share.token).document["messages"][-1]["content"] == "Second"


def test_revoking_removes_the_link_and_deleted_chats_take_their_copy(tmp_path) -> None:
    store = ShareStore(tmp_path / "shares")
    _, snapshot = snapshot_of(conversation(message("user", "Secret")))
    share = store.publish("user-1", "ctx-1", snapshot)
    assert store.revoke("user-1", "ctx-1") is True
    assert store.get(share.token) is None
    assert store.revoke("user-1", "ctx-1") is False

    other = store.publish("user-1", "ctx-2", snapshot)
    assert store.remove_contexts("user-1", ["ctx-2"]) == 1
    assert store.get(other.token) is None


def test_share_records_are_not_readable_across_owners(tmp_path) -> None:
    store = ShareStore(tmp_path / "shares")
    _, snapshot = snapshot_of(conversation(message("user", "Mine")))
    store.publish("user-1", "ctx-1", snapshot)
    assert store.find("user-2", "ctx-1") is None
    assert store.state("user-2", "ctx-1") == {"shared": False}
    # A token-shaped path segment cannot escape the shares directory.
    assert store.get("../accounts") is None


def test_public_page_is_the_chat_ui_without_a_composer() -> None:
    _, snapshot = snapshot_of(conversation(message("user", "Hi"), message("assistant", "Hello")))
    page = share_page(snapshot)
    assert "Read-only copy" in page
    assert "This copy cannot be continued or changed" in page
    # The chat's own components and styles, and not a stripped document.
    assert "/static/js/share.js" in page
    assert "/static/styles/chat.css" in page
    assert "/static/styles/reasoning.css" in page
    assert "id=\"chat-scroll\"" in page
    # No composer, no rail, no send box: a copy, not a chat.
    assert "<textarea" not in page
    assert "composer" not in page
    assert 'class="rail"' not in page and 'id="rail"' not in page


def test_snapshot_keeps_tool_calls_and_events_for_the_shared_ui() -> None:
    view = conversation(
        message(
            "assistant",
            "Ran it",
            trace=[
                {"id": "step-1", "kind": "tool", "title": "file_read", "tool": "file_read"},
                {"id": "step-2", "kind": "message", "content": "Done", "at_ms": 120},
            ],
            duration_ms=120,
        )
    )
    _, snapshot = snapshot_of(view)
    entry = snapshot["messages"][0]
    assert entry["trace"][0]["tool"] == "file_read"
    assert entry["duration_ms"] == 120
    assert isinstance(entry["events"], list)
    assert snapshot["message_count"] == 1


def test_public_page_escapes_output_in_its_preview() -> None:
    _, snapshot = snapshot_of(conversation(message("user", "<img src=x onerror=alert(1)>")))
    page = share_page(snapshot)
    assert "<img src=x" not in page
    assert "&lt;img" in page


def test_missing_link_page_explains_itself() -> None:
    page = missing_page()
    assert "This link is not available" in page
    assert "stopped sharing" in page


def test_too_large_a_chat_is_refused(monkeypatch) -> None:
    monkeypatch.setattr(export, "MAX_SNAPSHOT_BYTES", 10)
    with pytest.raises(export.SnapshotTooLarge):
        snapshot_of(conversation(message("user", "A message longer than ten bytes")))


# -- the routes -------------------------------------------------------------


def _app(tmp_path, view):
    """The two routers over a space that holds one conversation."""
    from fastapi import APIRouter, FastAPI
    from fastapi.testclient import TestClient

    from web_chat.export_api import register_export_routes, register_public_share_routes
    from web_chat.identity import User

    class Manager:
        def conversation_view(self, context_id):
            return view if context_id == view["id"] else None

        def has_context(self, context_id):
            return context_id is not None and context_id == view["id"]

    class Space:
        def context_manager(self):
            return Manager()

    async def current_user():
        return User(id="user-1", username="one", role="user")

    async def current_space():
        return Space()

    store = ShareStore(tmp_path / "shares")
    app = FastAPI()
    api = APIRouter()
    register_export_routes(api, current_user, current_space, store)
    register_public_share_routes(app, store)
    app.include_router(api)
    return TestClient(app), store


def test_export_route_answers_a_file(tmp_path) -> None:
    client, _ = _app(tmp_path, conversation(message("user", "Hello"), message("assistant", "Hi")))
    answer = client.get("/api/chat/conversations/ctx-1/export?format=md")
    assert answer.status_code == 200
    assert answer.text.startswith("# A chat")
    assert "attachment" in answer.headers["content-disposition"]

    word = client.get("/api/chat/conversations/ctx-1/export?format=docx")
    assert word.status_code == 200
    assert word.content.startswith(b"PK")

    pdf = client.get("/api/chat/conversations/ctx-1/export?format=pdf")
    assert pdf.status_code == 200
    assert pdf.headers["content-type"] == "application/pdf"
    assert pdf.content.startswith(b"%PDF-")

    missing = client.get("/api/chat/conversations/unknown/export")
    assert missing.status_code == 404


def test_publish_share_and_stop_it(tmp_path) -> None:
    client, _ = _app(tmp_path, conversation(message("user", "Public words")))
    state = client.get("/api/chat/conversations/ctx-1/share")
    assert state.json() == {"shared": False}

    published = client.post("/api/chat/conversations/ctx-1/share", json={})
    assert published.status_code == 200
    path = published.json()["path"]
    page = client.get(path)
    assert page.status_code == 200
    assert "Read-only copy" in page.text
    assert page.headers["content-security-policy"].startswith("default-src 'none'")
    public = client.get(f"/api/public/shares/{published.json()['token']}")
    assert public.status_code == 200
    assert public.json()["document"]["messages"][0]["content"] == "Public words"

    stopped = client.delete("/api/chat/conversations/ctx-1/share")
    assert stopped.json()["shared"] is False
    assert client.get(path).status_code == 404


def test_empty_chat_is_not_published(tmp_path) -> None:
    client, _ = _app(tmp_path, conversation())
    answer = client.post("/api/chat/conversations/ctx-1/share", json={})
    assert answer.status_code == 400
