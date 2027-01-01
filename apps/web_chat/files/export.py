"""A conversation as a document: Markdown, HTML, DOCX and PDF.

One reader of the stored chat (``document_of``) and one small Markdown parser
feed every writer, so the four formats show the same thing: the user's and the
agent's messages in order, with code, lists, tables, quotes, links and images.
Traces, tool payloads, approvals and queued messages are not part of a chat's
document - they are the working record, not the conversation.

Markdown is the source format: a message is written by the model as Markdown,
and the HTML page (a shared chat) and the two binary formats are renderings of
it. The writers are kept behind functions so PDF and DOCX libraries are only
imported when such a file is asked for: a server that never exports pays
nothing for them.
"""

from __future__ import annotations

import base64
import html
import io
import re
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Iterable, Optional, Sequence, Union
from xml.sax.saxutils import escape as xml_escape

from core.interruption import is_legacy_project_context_seed

#: What a shared snapshot may hold, images included: a chat larger than this is
#: refused rather than written to a public file. The page itself has no limit.
MAX_SNAPSHOT_BYTES = 16 * 1024 * 1024

#: The most of a data URL an export embeds in Markdown; larger images stay out
#: of the text file, which is meant to be read rather than to carry a gallery.
MARKDOWN_IMAGE_BYTES = 512 * 1024


def missing_export_dependencies() -> list[str]:
    """Which file formats this environment cannot write, for a startup warning.

    Both writers are declared in ``pyproject.toml``; a deployment that updated
    the code without reinstalling the package has the chat and shares, but not
    PDF or Word. Saying so in the log is friendlier than a 503 after a click.
    """
    import importlib.util

    missing: list[str] = []
    if importlib.util.find_spec("reportlab") is None:
        missing.append("PDF (reportlab)")
    if importlib.util.find_spec("docx") is None:
        missing.append("Word (python-docx)")
    return missing


# --------------------------------------------------------------------------- #
# The document
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class ExportMessage:
    """One message of the conversation, as every writer sees it."""

    role: str
    text: str
    timestamp: str = ""
    images: tuple[str, ...] = ()
    #: "continuation" for the marker Continue writes; "" for an ordinary turn.
    kind: str = ""
    #: Why a turn stopped early (web_chat.views.serialize_message).
    interruption: str = ""


@dataclass(frozen=True)
class ExportDocument:
    title: str
    messages: tuple[ExportMessage, ...]
    created_at: str = ""
    updated_at: str = ""
    agent: str = ""

    @property
    def message_count(self) -> int:
        return len(self.messages)

    def as_snapshot(self) -> dict[str, Any]:
        """A JSON-safe record: what a shared link keeps, and all a page needs."""
        return {
            "title": self.title,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "agent": self.agent,
            "messages": [
                {
                    "role": message.role,
                    "text": message.text,
                    "timestamp": message.timestamp,
                    "images": list(message.images),
                    "kind": message.kind,
                    "interruption": message.interruption,
                }
                for message in self.messages
            ],
        }

    @classmethod
    def from_snapshot(cls, snapshot: dict[str, Any]) -> "ExportDocument":
        messages = tuple(
            ExportMessage(
                role=str(item.get("role") or "assistant"),
                text=str(item.get("text") or ""),
                timestamp=str(item.get("timestamp") or ""),
                images=tuple(str(url) for url in item.get("images") or () if isinstance(url, str)),
                kind=str(item.get("kind") or ""),
                interruption=str(item.get("interruption") or ""),
            )
            for item in snapshot.get("messages") or ()
            if isinstance(item, dict)
        )
        return cls(
            title=str(snapshot.get("title") or "Chat"),
            messages=messages,
            created_at=str(snapshot.get("created_at") or ""),
            updated_at=str(snapshot.get("updated_at") or ""),
            agent=str(snapshot.get("agent") or ""),
        )


def _text_of(message: Any) -> str:
    if hasattr(message, "get_text_content"):
        text = message.get_text_content()
    else:
        text = str(getattr(message, "content", "") or "")
    from core.context import strip_service_context_footer

    return strip_service_context_footer(text or "")


def _images_of(message: Any) -> tuple[str, ...]:
    from schemas.schemas import ImageContent

    parts = message.get_images() if hasattr(message, "get_images") else []
    return tuple(
        part.image_url.url
        for part in parts
        if isinstance(part, ImageContent) and getattr(part.image_url, "url", "")
    )


def document_of(view: dict[str, Any]) -> ExportDocument:
    """The conversation *view* (ContextManager.conversation_view) as a document.

    Only what a reader of the chat saw: user and assistant messages, in order.
    A carried-context seed a Continue wrote is kept as the agent's briefing; a
    project's automatic seed is not (it is no longer written, and one an old
    build left behind is not part of the dialogue). Tool results, compaction
    markers, system messages and the model's private trace are not.
    """
    from web_chat.files.views import conversation_title, serialize_message

    messages: list[ExportMessage] = []
    for stored in view.get("messages") or ():
        from web_chat.trace import is_tool_result

        if is_tool_result(stored) or is_legacy_project_context_seed(stored):
            continue
        record = serialize_message(stored)
        role = record.get("role") or "assistant"
        if role not in {"user", "assistant"}:
            continue
        if record.get("kind") == "compaction":
            continue
        text = _text_of(stored)
        if not text and not record.get("images"):
            continue
        interruption = ""
        if record.get("interruption"):
            interruption = str(record["interruption"].get("reason") or "")
        messages.append(
            ExportMessage(
                role=role,
                text=text,
                timestamp=str(record.get("timestamp") or ""),
                images=tuple(record.get("images") or ()),
                kind=str(record.get("kind") or ""),
                interruption=interruption,
            )
        )
    metadata = view.get("metadata") or {}
    agent = str(
        metadata.get("routed_agent") or metadata.get("agent_key") or metadata.get("routed_system") or ""
    )
    created = messages[0].timestamp if messages else ""
    return ExportDocument(
        title=conversation_title(view),
        messages=tuple(messages),
        created_at=created,
        updated_at=str(view.get("updated_at") or ""),
        agent=agent,
    )


def snapshot_of(view: dict[str, Any]) -> tuple[ExportDocument, dict[str, Any]]:
    """The file document and the public copy of a chat.

    The public copy is what the chat's own page renders (web_chat/js/share.js),
    so it keeps more than the file writers read: the full reasoning trace of
    every turn - tool calls, their results and nested steps included - the
    public events, the presented interfaces and the turn's timings. That is
    what makes a shared page look like the chat it came from instead of a
    stripped transcript. Editing, forking, deleting, continuing and sending
    are page capabilities, not data: the public page simply has no controls
    for them, and the snapshot is never read back into an agent.
    """
    from web_chat.observer import public_message_events
    from web_chat.trace import is_tool_result
    from web_chat.files.views import serialize_message

    messages: list[dict[str, Any]] = []
    for stored in view.get("messages") or ():
        if is_tool_result(stored) or is_legacy_project_context_seed(stored):
            continue
        record = serialize_message(stored)
        if record.get("role") not in {"user", "assistant", "system"}:
            continue
        record["events"] = public_message_events(stored)
        # A copy is not a branchable conversation: no version switcher, no
        # Restore, and an interruption never offers Continue.
        record["versions"] = None
        record["checkpoint"] = None
        interruption = record.get("interruption")
        if isinstance(interruption, dict):
            interruption["resumable"] = False
        messages.append(record)

    document = document_of(view)
    snapshot = {
        "version": 2,
        "title": document.title,
        "created_at": document.created_at,
        "updated_at": document.updated_at,
        "agent": document.agent,
        "message_count": len(messages),
        "messages": messages,
    }
    size = len(snapshot_text(snapshot).encode("utf-8"))
    if size > MAX_SNAPSHOT_BYTES:
        raise SnapshotTooLarge(size)
    return document, snapshot


class SnapshotTooLarge(ValueError):
    """A chat whose snapshot would exceed :data:`MAX_SNAPSHOT_BYTES`."""

    def __init__(self, size: int) -> None:
        super().__init__(
            f"This chat is too large to share ({size // (1024 * 1024)} MB of text and images)."
        )
        self.size = size


def snapshot_text(snapshot: dict[str, Any]) -> str:
    import json

    return json.dumps(snapshot, ensure_ascii=False, separators=(",", ":"))


# --------------------------------------------------------------------------- #
# Markdown parsing
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class Text:
    value: str


@dataclass(frozen=True)
class CodeSpan:
    value: str


@dataclass(frozen=True)
class Strong:
    children: tuple["Inline", ...]


@dataclass(frozen=True)
class Emphasis:
    children: tuple["Inline", ...]


@dataclass(frozen=True)
class Link:
    children: tuple["Inline", ...]
    href: str


Inline = Union[Text, CodeSpan, Strong, Emphasis, Link]


@dataclass(frozen=True)
class Paragraph:
    inlines: tuple[Inline, ...]


@dataclass(frozen=True)
class Heading:
    level: int
    inlines: tuple[Inline, ...]


@dataclass(frozen=True)
class CodeBlock:
    text: str
    language: str = ""


@dataclass(frozen=True)
class Quote:
    blocks: tuple["Block", ...]


@dataclass(frozen=True)
class ListBlock:
    ordered: bool
    items: tuple[tuple["Block", ...], ...]


@dataclass(frozen=True)
class Table:
    head: tuple[tuple[Inline, ...], ...]
    rows: tuple[tuple[tuple[Inline, ...], ...], ...]


@dataclass(frozen=True)
class Rule:
    pass


Block = Union[Paragraph, Heading, CodeBlock, Quote, ListBlock, Table, Rule]


_INLINE = re.compile(
    r"`([^`\n]+)`"
    r"|!\[([^\]]*)\]\(([^)\s]+)(?:\s+\"[^\"]*\")?\)"
    r"|\[([^\]]*)\]\(([^)\s]+)(?:\s+\"[^\"]*\")?\)"
    r"|\*\*(.+?)\*\*"
    r"|__(.+?)__"
    r"|(?<![\w*])\*(?!\s)(.+?)(?<!\s)\*(?![\w*])"
    r"|(?<![\w_])_(?!\s)(.+?)(?<!\s)_(?![\w_])"
    r"|~~(.+?)~~"
    r"|<(https?://[^>\s]+)>",
    re.S,
)

_SAFE_HREF = re.compile(r"^(https?://|mailto:|#|/|\.\.?/)", re.I)
_SAFE_IMAGE = re.compile(r"^(data:image/|https?://|/)", re.I)


def safe_href(value: str) -> Optional[str]:
    """A link target a page may carry; ``javascript:`` and the like are text."""
    href = (value or "").strip()
    return href if _SAFE_HREF.match(href) else None


def safe_image_src(value: str) -> Optional[str]:
    src = (value or "").strip()
    return src if _SAFE_IMAGE.match(src) else None


def parse_inline(source: str) -> tuple[Inline, ...]:
    """Markdown inline markup as a flat (but nestable) token list."""
    out: list[Inline] = []
    position = 0
    for match in _INLINE.finditer(source or ""):
        if match.start() > position:
            out.append(Text(source[position : match.start()]))
        code, image_alt, image_src, link_text, link_href, strong2, strong_, em2, em_, strike, auto = match.groups()
        if code is not None:
            out.append(CodeSpan(code))
        elif image_alt is not None:
            src = safe_image_src(image_src)
            if src:
                out.append(Link(parse_inline(image_alt or "image"), src))
            else:
                out.append(Text(match.group(0)))
        elif link_text is not None:
            href = safe_href(link_href)
            children = parse_inline(link_text or link_href or "")
            out.append(Link(children, href) if href else Text(match.group(0)))
        elif strong2 is not None or strong_ is not None:
            out.append(Strong(parse_inline(strong2 if strong2 is not None else strong_)))
        elif em2 is not None or em_ is not None:
            out.append(Emphasis(parse_inline(em2 if em2 is not None else em_)))
        elif strike is not None:
            # Strikethrough has no PDF/DOCX equivalent in this writer; keep the words.
            out.append(Text(strike))
        elif auto is not None:
            out.append(Link((Text(auto),), auto))
        position = match.end()
    if position < len(source or ""):
        out.append(Text(source[position:]))
    return _merge_text(out)


def _merge_text(tokens: Iterable[Inline]) -> tuple[Inline, ...]:
    merged: list[Inline] = []
    for token in tokens:
        if isinstance(token, Text) and merged and isinstance(merged[-1], Text):
            merged[-1] = Text(merged[-1].value + token.value)
        elif not (isinstance(token, Text) and not token.value):
            merged.append(token)
    return tuple(merged)


_FENCE = re.compile(r"^\s*(```+|~~~+)\s*([A-Za-z0-9_+.-]*)\s*$")
_HEADING = re.compile(r"^(#{1,6})\s+(.*?)\s*#*\s*$")
_RULE = re.compile(r"^\s*([-*_])(?:\s*\1){2,}\s*$")
_LIST = re.compile(r"^(\s*)([-+*]|\d+[.)])\s+(.*)$")
_TABLE_RULE = re.compile(r"^\s*\|?\s*:?-{2,}:?\s*(\|\s*:?-{2,}:?\s*)+\|?\s*$")


def parse_markdown(source: str) -> tuple[Block, ...]:
    """A message's Markdown as blocks. Tolerant of half-written markup.

    Deliberately small: headings, paragraphs, fenced code, lists, quotes,
    tables, rules and inline markup. That is what a chat answer uses; anything
    else stays its literal text instead of disappearing.
    """
    lines = (source or "").replace("\r\n", "\n").replace("\r", "\n").split("\n")
    blocks, _ = _parse_blocks(lines, 0, stop=None)
    return tuple(blocks)


def _starts_block(line: str) -> bool:
    return bool(
        _FENCE.match(line)
        or _HEADING.match(line)
        or _RULE.match(line)
        or _LIST.match(line)
        or line.lstrip().startswith(">")
    )


def _parse_blocks(
    lines: Sequence[str], start: int, *, stop: Optional[int]
) -> tuple[list[Block], int]:
    blocks: list[Block] = []
    index = start
    limit = len(lines) if stop is None else stop
    while index < limit:
        line = lines[index]
        if not line.strip():
            index += 1
            continue

        fence = _FENCE.match(line)
        if fence:
            marker, language = fence.group(1), fence.group(2)
            index += 1
            body: list[str] = []
            while index < limit and not re.match(rf"^\s*{re.escape(marker[0])}{{{len(marker)},}}\s*$", lines[index]):
                body.append(lines[index])
                index += 1
            if index < limit:
                index += 1
            blocks.append(CodeBlock("\n".join(body), language))
            continue

        heading = _HEADING.match(line)
        if heading:
            blocks.append(Heading(len(heading.group(1)), parse_inline(heading.group(2))))
            index += 1
            continue

        if _RULE.match(line):
            blocks.append(Rule())
            index += 1
            continue

        if line.lstrip().startswith(">"):
            quoted: list[str] = []
            while index < limit and (lines[index].lstrip().startswith(">") or not lines[index].strip()):
                if not lines[index].strip() and index + 1 < limit and not lines[index + 1].lstrip().startswith(">"):
                    break
                quoted.append(re.sub(r"^\s*>\s?", "", lines[index]))
                index += 1
            inner, _ = _parse_blocks(quoted, 0, stop=None)
            blocks.append(Quote(tuple(inner)))
            continue

        if _LIST.match(line):
            block, index = _parse_list(lines, index, limit)
            blocks.append(block)
            continue

        if "|" in line and index + 1 < limit and _TABLE_RULE.match(lines[index + 1]):
            rows: list[list[str]] = []
            header = _split_row(line)
            index += 2
            while index < limit and "|" in lines[index] and lines[index].strip():
                rows.append(_split_row(lines[index]))
                index += 1
            width = len(header)
            blocks.append(
                Table(
                    head=tuple(parse_inline(cell) for cell in header),
                    rows=tuple(
                        tuple(parse_inline(cell) for cell in (row + [""] * width)[:width])
                        for row in rows
                    ),
                )
            )
            continue

        # A paragraph runs to a blank line or the start of another block. A
        # line that looks like a block mid-paragraph is kept as text: models
        # sometimes write "#1" or "1." in prose.
        paragraph: list[str] = [line.strip()]
        index += 1
        while index < limit and lines[index].strip() and not _starts_block(lines[index]):
            paragraph.append(lines[index].strip())
            index += 1
        blocks.append(Paragraph(parse_inline(" ".join(paragraph))))
    return blocks, index


def _split_row(line: str) -> list[str]:
    text = line.strip()
    if text.startswith("|"):
        text = text[1:]
    if text.endswith("|"):
        text = text[:-1]
    return [cell.strip() for cell in text.split("|")]


def _parse_list(
    lines: Sequence[str], start: int, limit: int
) -> tuple[ListBlock, int]:
    """A list, nested lists included: an indented marker starts a sub-list.

    The list's region is collected first (its items, their continuation lines,
    blank lines inside it), then each item is de-indented and parsed as blocks
    of its own. That is where nesting comes from: a marker indented past the
    item's content becomes a list inside the item, not a sibling of it.
    """
    first = _LIST.match(lines[start])
    assert first is not None
    ordered = first.group(2)[0].isdigit()
    base_indent = len(first.group(1).expandtabs(4))

    # The region: markers at this level and everything indented under them. It
    # ends at a line that belongs to the outer document, or at a marker of the
    # other kind on this level (Markdown starts a new list there).
    index = start
    region: list[int] = []
    while index < limit:
        line = lines[index]
        if not line.strip():
            look = index
            while look < limit and not lines[look].strip():
                look += 1
            if look >= limit:
                break
            following = lines[look]
            marker = _LIST.match(following)
            indent = len(following) - len(following.lstrip())
            if marker is not None:
                if len(marker.group(1).expandtabs(4)) < base_indent:
                    break
            elif indent <= base_indent:
                break
            region.extend(range(index, look))
            index = look
            continue
        marker = _LIST.match(line)
        if marker is not None:
            marker_indent = len(marker.group(1).expandtabs(4))
            if marker_indent < base_indent:
                break
            if marker_indent == base_indent and marker.group(2)[0].isdigit() != ordered:
                break
            region.append(index)
            index += 1
            continue
        indent = len(line) - len(line.lstrip())
        if indent <= base_indent:
            break
        region.append(index)
        index += 1

    items: list[tuple[Block, ...]] = []
    position = 0
    while position < len(region):
        line_index = region[position]
        match = _LIST.match(lines[line_index])
        if match is None or len(match.group(1).expandtabs(4)) != base_indent:
            position += 1
            continue
        body: list[str] = [match.group(3)]
        position += 1
        while position < len(region):
            following_index = region[position]
            following = lines[following_index]
            nested = _LIST.match(following)
            if nested is not None and len(nested.group(1).expandtabs(4)) == base_indent:
                break  # the next item
            if not following.strip():
                body.append("")
            else:
                # What the marker and its following space take, then the extra
                # indentation that made this line part of the item.
                cut = min(len(following) - len(following.lstrip()), base_indent + 2)
                body.append(following[cut:])
            position += 1
        item_blocks, _ = _parse_blocks(body, 0, stop=None)
        items.append(tuple(item_blocks))
    return ListBlock(ordered, tuple(items)), index


# --------------------------------------------------------------------------- #
# Markdown writer
# --------------------------------------------------------------------------- #


def readable_time(value: str) -> str:
    """An ISO timestamp as a person reads it; anything else stays as it is."""
    return _stamp(value)


def _stamp(value: str) -> str:
    """The formatter behind :func:`readable_time`."""
    try:
        moment = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return value
    return moment.strftime("%d %b %Y, %H:%M")


def document_markdown(document: ExportDocument) -> str:
    lines = [f"# {document.title}", ""]
    meta = ["Exported from Grid"]
    if document.created_at:
        meta.append(_stamp(document.created_at))
    if document.agent:
        meta.append(f"agent: {document.agent}")
    lines += [f"_{' · '.join(meta)}_", ""]
    for message in document.messages:
        if message.kind == "continuation":
            lines += ["---", "", "> _Continued_", ""]
            continue
        who = "You" if message.role == "user" else "Grid"
        heading = f"## {who}"
        if message.timestamp and message.role == "assistant":
            heading += f" — {_stamp(message.timestamp)}"
        lines += [heading, "", message.text.strip(), ""]
        for image in message.images:
            if len(image) <= MARKDOWN_IMAGE_BYTES:
                lines += [f"![Image]({image})", ""]
        if message.interruption:
            lines += [f"> _Stopped: {message.interruption.replace('_', ' ')}_", ""]
    return "\n".join(lines).rstrip() + "\n"


# --------------------------------------------------------------------------- #
# HTML writer (a shared page)
# --------------------------------------------------------------------------- #


def inlines_html(tokens: Sequence[Inline]) -> str:
    out: list[str] = []
    for token in tokens:
        if isinstance(token, Text):
            out.append(html.escape(token.value))
        elif isinstance(token, CodeSpan):
            out.append(f"<code>{html.escape(token.value)}</code>")
        elif isinstance(token, Strong):
            out.append(f"<strong>{inlines_html(token.children)}</strong>")
        elif isinstance(token, Emphasis):
            out.append(f"<em>{inlines_html(token.children)}</em>")
        elif isinstance(token, Link):
            href = safe_href(token.href)
            body = inlines_html(token.children)
            if href is None:
                out.append(body)
            else:
                out.append(f'<a href="{html.escape(href)}" rel="noopener noreferrer nofollow">{body}</a>')
    return "".join(out)


def blocks_html(blocks: Sequence[Block], *, heading_offset: int = 2) -> str:
    out: list[str] = []
    for block in blocks:
        if isinstance(block, Paragraph):
            out.append(f"<p>{inlines_html(block.inlines)}</p>")
        elif isinstance(block, Heading):
            level = min(6, block.level + heading_offset)
            out.append(f"<h{level}>{inlines_html(block.inlines)}</h{level}>")
        elif isinstance(block, CodeBlock):
            language = f' class="language-{html.escape(block.language)}"' if block.language else ""
            out.append(f"<pre><code{language}>{html.escape(block.text)}</code></pre>")
        elif isinstance(block, Quote):
            out.append(f"<blockquote>{blocks_html(block.blocks, heading_offset=heading_offset)}</blockquote>")
        elif isinstance(block, ListBlock):
            tag = "ol" if block.ordered else "ul"
            items = "".join(f"<li>{blocks_html(item, heading_offset=heading_offset)}</li>" for item in block.items)
            out.append(f"<{tag}>{items}</{tag}>")
        elif isinstance(block, Table):
            head = "".join(f"<th>{inlines_html(cell)}</th>" for cell in block.head)
            rows = "".join(
                "<tr>" + "".join(f"<td>{inlines_html(cell)}</td>" for cell in row) + "</tr>"
                for row in block.rows
            )
            out.append(f"<table><thead><tr>{head}</tr></thead><tbody>{rows}</tbody></table>")
        elif isinstance(block, Rule):
            out.append("<hr>")
    return "".join(out)


def message_html(message: ExportMessage, *, heading_offset: int = 2) -> str:
    if message.kind == "continuation":
        return '<p class="share-continued"><span>Continued</span></p>'
    who = "You" if message.role == "user" else "Grid"
    stamp = f'<time datetime="{html.escape(message.timestamp)}">{html.escape(_stamp(message.timestamp))}</time>' if message.timestamp and message.role == "assistant" else ""
    body = blocks_html(parse_markdown(message.text), heading_offset=heading_offset)
    images = "".join(
        f'<figure><img src="{html.escape(src)}" alt="Image from the chat" loading="lazy"></figure>'
        for src in message.images
        if safe_image_src(src)
    )
    stopped = (
        f'<p class="share-stopped">Stopped: {html.escape(message.interruption.replace("_", " "))}</p>'
        if message.interruption
        else ""
    )
    return (
        f'<article class="share-message share-message--{html.escape(message.role)}">'
        f'<header><span class="share-who">{who}</span>{stamp}</header>'
        f'<div class="share-body">{body}{images}{stopped}</div>'
        "</article>"
    )


def document_html(document: ExportDocument) -> str:
    articles = "\n".join(message_html(message, heading_offset=2) for message in document.messages)
    if not articles:
        articles = '<p class="share-empty">This chat has no messages yet.</p>'
    meta = " · ".join(
        part
        for part in (
            _stamp(document.created_at) if document.created_at else "",
            document.agent,
            f"{document.message_count} messages",
        )
        if part
    )
    return (
        f'<h1 class="share-title">{html.escape(document.title)}</h1>'
        f'<p class="share-meta">{html.escape(meta)}</p>'
        f'<div class="share-thread">{articles}</div>'
    )


# --------------------------------------------------------------------------- #
# DOCX writer
# --------------------------------------------------------------------------- #


def _docx_hyperlink(paragraph: Any, url: str, text: str) -> None:
    """A real Word hyperlink, which python-docx does not expose directly."""
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn

    link = OxmlElement("w:hyperlink")
    link.set(qn("r:id"), paragraph.part.relate_to(url, "http://schemas.openxmlformats.org/officeDocument/2006/relationships/hyperlink", is_external=True))
    run = OxmlElement("w:r")
    properties = OxmlElement("w:rPr")
    color = OxmlElement("w:color")
    color.set(qn("w:val"), "1155CC")
    underline = OxmlElement("w:u")
    underline.set(qn("w:val"), "single")
    properties.append(color)
    properties.append(underline)
    run.append(properties)
    node = OxmlElement("w:t")
    node.text = text
    node.set(qn("xml:space"), "preserve")
    run.append(node)
    link.append(run)
    paragraph._p.append(link)


def _docx_inlines(paragraph: Any, tokens: Sequence[Inline], *, bold: bool = False, italic: bool = False) -> None:
    for token in tokens:
        if isinstance(token, Text):
            run = paragraph.add_run(token.value)
            run.bold = bold or None
            run.italic = italic or None
        elif isinstance(token, CodeSpan):
            run = paragraph.add_run(token.value)
            run.font.name = "Consolas"
            run.font.size = _docx_size(9)
            run.bold = bold or None
            run.italic = italic or None
        elif isinstance(token, Strong):
            _docx_inlines(paragraph, token.children, bold=True, italic=italic)
        elif isinstance(token, Emphasis):
            _docx_inlines(paragraph, token.children, bold=bold, italic=True)
        elif isinstance(token, Link):
            href = safe_href(token.href)
            if href:
                text = "".join(child.value for child in token.children if isinstance(child, Text)) or href
                _docx_hyperlink(paragraph, href, text)
            else:
                _docx_inlines(paragraph, token.children, bold=bold, italic=italic)


def _docx_size(points: float) -> Any:
    from docx.shared import Pt

    return Pt(points)


def _docx_blocks(document: Any, blocks: Sequence[Block], *, quote: bool = False) -> None:
    for block in blocks:
        if isinstance(block, Paragraph):
            paragraph = document.add_paragraph()
            if quote:
                paragraph.paragraph_format.left_indent = _docx_size(18)
            _docx_inlines(paragraph, block.inlines)
        elif isinstance(block, Heading):
            level = min(3, max(1, block.level))
            paragraph = document.add_heading(level=level)
            _docx_inlines(paragraph, block.inlines, bold=True)
        elif isinstance(block, CodeBlock):
            paragraph = document.add_paragraph()
            paragraph.paragraph_format.left_indent = _docx_size(12)
            run = paragraph.add_run(block.text)
            run.font.name = "Consolas"
            run.font.size = _docx_size(9)
            _shade_docx(paragraph, "F4F4F6")
        elif isinstance(block, Quote):
            _docx_blocks(document, block.blocks, quote=True)
        elif isinstance(block, ListBlock):
            style = "List Number" if block.ordered else "List Bullet"
            for item in block.items:
                first = True
                for part in item:
                    if first and isinstance(part, Paragraph):
                        paragraph = document.add_paragraph(style=style)
                        _docx_inlines(paragraph, part.inlines)
                        first = False
                    else:
                        _docx_blocks(document, (part,), quote=quote)
                if first:
                    document.add_paragraph(style=style)
        elif isinstance(block, Table):
            width = max(len(block.head), *(len(row) for row in block.rows), 1)
            table = document.add_table(rows=1 + len(block.rows), cols=width)
            table.style = "Table Grid"
            for column in range(width):
                cell = table.rows[0].cells[column]
                cell.text = ""
                _docx_inlines(cell.paragraphs[0], block.head[column] if column < len(block.head) else ())
                for run in cell.paragraphs[0].runs:
                    run.bold = True
            for row_index, row in enumerate(block.rows, start=1):
                for column in range(width):
                    cell = table.rows[row_index].cells[column]
                    cell.text = ""
                    _docx_inlines(cell.paragraphs[0], row[column] if column < len(row) else ())
        elif isinstance(block, Rule):
            document.add_paragraph("─" * 24)


def _shade_docx(paragraph: Any, fill: str) -> None:
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn

    properties = paragraph._p.get_or_add_pPr()
    shading = OxmlElement("w:shd")
    shading.set(qn("w:val"), "clear")
    shading.set(qn("w:color"), "auto")
    shading.set(qn("w:fill"), fill)
    properties.append(shading)


def _data_url_bytes(url: str) -> Optional[bytes]:
    match = re.match(r"^data:image/[A-Za-z0-9.+-]+;base64,(.+)$", url or "", re.S)
    if not match:
        return None
    try:
        return base64.b64decode(match.group(1), validate=False)
    except (ValueError, TypeError):
        return None


def _docx_image_width(raw: bytes) -> Any:
    from docx.shared import Inches

    try:
        from PIL import Image

        with Image.open(io.BytesIO(raw)) as picture:
            pixels = picture.size[0]
        return Inches(min(6.0, max(1.5, pixels / 96)))
    except Exception:
        return Inches(4.5)


def document_docx(document: ExportDocument) -> bytes:
    """The document as Word bytes (python-docx)."""
    from docx import Document
    from docx.shared import Pt, RGBColor

    word = Document()
    normal = word.styles["Normal"]
    normal.font.name = "Calibri"
    normal.font.size = Pt(10.5)

    title = word.add_heading(document.title, level=0)
    title.runs[0].font.color.rgb = RGBColor(0x1F, 0x23, 0x28)
    meta = ["Exported from Grid"]
    if document.created_at:
        meta.append(_stamp(document.created_at))
    if document.agent:
        meta.append(f"agent: {document.agent}")
    paragraph = word.add_paragraph()
    run = paragraph.add_run(" · ".join(meta))
    run.italic = True
    run.font.size = Pt(9)
    run.font.color.rgb = RGBColor(0x5C, 0x63, 0x6E)

    for message in document.messages:
        if message.kind == "continuation":
            marker = word.add_paragraph()
            marker.alignment = 1
            run = marker.add_run("— Continued —")
            run.italic = True
            run.font.color.rgb = RGBColor(0x8A, 0x90, 0x99)
            continue
        who = "You" if message.role == "user" else "Grid"
        heading = word.add_heading(who, level=2)
        if message.timestamp and message.role == "assistant":
            stamp = heading.add_run(f"  {_stamp(message.timestamp)}")
            stamp.font.size = Pt(8)
            stamp.font.color.rgb = RGBColor(0x8A, 0x90, 0x99)
            stamp.bold = False
        _docx_blocks(word, parse_markdown(message.text))
        for image in message.images:
            raw = _data_url_bytes(image)
            if raw is None:
                continue
            try:
                word.add_picture(io.BytesIO(raw), width=_docx_image_width(raw))
            except Exception:
                continue
        if message.interruption:
            note = word.add_paragraph()
            run = note.add_run(f"Stopped: {message.interruption.replace('_', ' ')}")
            run.italic = True
            run.font.size = Pt(9)
            run.font.color.rgb = RGBColor(0x9A, 0x4B, 0x4B)

    buffer = io.BytesIO()
    word.save(buffer)
    return buffer.getvalue()


# --------------------------------------------------------------------------- #
# PDF writer
# --------------------------------------------------------------------------- #

#: Where a TrueType font with Cyrillic and Greek coverage usually lives. The
#: PDF writer needs one: ReportLab's built-in fonts cover Latin only.
_FONT_CANDIDATES = (
    ("DejaVuSans.ttf", "DejaVuSans-Bold.ttf", "DejaVuSans-Oblique.ttf", "DejaVuSansMono.ttf"),
    ("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
     "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
     "/usr/share/fonts/truetype/dejavu/DejaVuSans-Oblique.ttf",
     "/usr/share/fonts/truetype/dejavu/DejaVuSansMono.ttf"),
    ("/usr/share/fonts/dejavu/DejaVuSans.ttf",
     "/usr/share/fonts/dejavu/DejaVuSans-Bold.ttf",
     "/usr/share/fonts/dejavu/DejaVuSans-Oblique.ttf",
     "/usr/share/fonts/dejavu/DejaVuSansMono.ttf"),
    ("C:/Windows/Fonts/segoeui.ttf", "C:/Windows/Fonts/segoeuib.ttf", "C:/Windows/Fonts/segoeuii.ttf", "C:/Windows/Fonts/consola.ttf"),
    ("/System/Library/Fonts/Supplemental/Arial.ttf", "/System/Library/Fonts/Supplemental/Arial Bold.ttf", "/System/Library/Fonts/Supplemental/Arial Italic.ttf", "/System/Library/Fonts/Supplemental/Courier New.ttf"),
)

_FONTS: Optional[dict[str, str]] = None


def _fonts() -> dict[str, str]:
    """Register a Unicode font family once; fall back to the built-in fonts."""
    global _FONTS
    if _FONTS is not None:
        return _FONTS
    from pathlib import Path

    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.ttfonts import TTFont

    for regular, bold, italic, mono in _FONT_CANDIDATES:
        candidates = (regular, bold, italic, mono)
        if not all(Path(path).is_file() for path in candidates):
            continue
        try:
            pdfmetrics.registerFont(TTFont("GridSans", regular))
            pdfmetrics.registerFont(TTFont("GridSans-Bold", bold))
            pdfmetrics.registerFont(TTFont("GridSans-Italic", italic))
            pdfmetrics.registerFont(TTFont("GridMono", mono))
            pdfmetrics.registerFontFamily(
                "GridSans", normal="GridSans", bold="GridSans-Bold", italic="GridSans-Italic", boldItalic="GridSans-Bold"
            )
            _FONTS = {
                "body": "GridSans",
                "bold": "GridSans-Bold",
                "italic": "GridSans-Italic",
                "mono": "GridMono",
            }
            return _FONTS
        except Exception:
            continue
    _FONTS = {"body": "Helvetica", "bold": "Helvetica-Bold", "italic": "Helvetica-Oblique", "mono": "Courier"}
    return _FONTS


def _pdf_inlines(tokens: Sequence[Inline]) -> str:
    out: list[str] = []
    for token in tokens:
        if isinstance(token, Text):
            out.append(xml_escape(token.value))
        elif isinstance(token, CodeSpan):
            out.append(f'<font name="{_fonts()["mono"]}">{xml_escape(token.value)}</font>')
        elif isinstance(token, Strong):
            out.append(f"<b>{_pdf_inlines(token.children)}</b>")
        elif isinstance(token, Emphasis):
            out.append(f"<i>{_pdf_inlines(token.children)}</i>")
        elif isinstance(token, Link):
            href = safe_href(token.href)
            body = _pdf_inlines(token.children)
            if href:
                target = xml_escape(href, {'"': "&quot;"})
                out.append(f'<link href="{target}">{body}</link>')
            else:
                out.append(body)
    return "".join(out)


def _pdf_styles() -> dict[str, Any]:
    from reportlab.lib import colors
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.lib.units import mm

    fonts = _fonts()
    ink = colors.HexColor("#1F2328")
    muted = colors.HexColor("#5C636E")
    accent = colors.HexColor("#3B5BDB")
    return {
        "title": ParagraphStyle("GridTitle", fontName=fonts["bold"], fontSize=20, leading=25, textColor=ink, spaceAfter=4),
        "meta": ParagraphStyle("GridMeta", fontName=fonts["body"], fontSize=8.5, leading=12, textColor=muted, spaceAfter=14),
        "h1": ParagraphStyle("GridH1", fontName=fonts["bold"], fontSize=15, leading=20, textColor=ink, spaceBefore=14, spaceAfter=6),
        "h2": ParagraphStyle("GridH2", fontName=fonts["bold"], fontSize=13, leading=18, textColor=ink, spaceBefore=12, spaceAfter=5),
        "h3": ParagraphStyle("GridH3", fontName=fonts["bold"], fontSize=11.5, leading=16, textColor=ink, spaceBefore=10, spaceAfter=4),
        "body": ParagraphStyle("GridBody", fontName=fonts["body"], fontSize=10, leading=15, textColor=ink, spaceAfter=7),
        "quote": ParagraphStyle(
            "GridQuote", fontName=fonts["italic"], fontSize=10, leading=15, textColor=muted,
            leftIndent=12, borderPadding=(2, 0, 2, 8), borderWidth=0, spaceAfter=7,
        ),
        "code": ParagraphStyle(
            "GridCode", fontName=fonts["mono"], fontSize=8.5, leading=11.5, textColor=ink,
            backColor=colors.HexColor("#F4F4F6"), borderPadding=(6, 6, 6, 6), leftIndent=4, spaceBefore=2, spaceAfter=9,
        ),
        "cell": ParagraphStyle("GridCell", fontName=fonts["body"], fontSize=8.5, leading=11.5, textColor=ink),
        "cell_head": ParagraphStyle("GridCellHead", fontName=fonts["bold"], fontSize=8.5, leading=11.5, textColor=ink),
        "who": ParagraphStyle("GridWho", fontName=fonts["bold"], fontSize=9.5, leading=13, textColor=accent, spaceBefore=12, spaceAfter=2),
        "stamp": ParagraphStyle("GridStamp", fontName=fonts["body"], fontSize=7.5, leading=10, textColor=muted, spaceAfter=3),
        "rule": ParagraphStyle("GridRule", fontName=fonts["body"], fontSize=8, leading=10, textColor=muted, alignment=1, spaceBefore=8, spaceAfter=8),
        "note": ParagraphStyle("GridNote", fontName=fonts["italic"], fontSize=8.5, leading=12, textColor=colors.HexColor("#9A4B4B"), spaceAfter=6),
        "page": (mm, mm),
    }


def _pdf_blocks(blocks: Sequence[Block], styles: dict[str, Any]) -> list[Any]:
    from reportlab.lib import colors
    from reportlab.lib.units import mm
    from reportlab.platypus import ListFlowable, ListItem, Paragraph as PdfParagraph, Preformatted, Spacer, Table as PdfTable, TableStyle

    flow: list[Any] = []
    for block in blocks:
        if isinstance(block, Paragraph):
            flow.append(PdfParagraph(_pdf_inlines(block.inlines), styles["body"]))
        elif isinstance(block, Heading):
            style = styles["h1"] if block.level <= 1 else styles["h2"] if block.level == 2 else styles["h3"]
            flow.append(PdfParagraph(_pdf_inlines(block.inlines), style))
        elif isinstance(block, CodeBlock):
            flow.append(Preformatted(block.text, styles["code"], maxLineLength=96))
        elif isinstance(block, Quote):
            inner = _pdf_blocks(block.blocks, styles)
            for item in inner:
                if isinstance(item, PdfParagraph) and getattr(item.style, "name", "") == "GridBody":
                    item.style = styles["quote"]
            flow.extend(inner)
        elif isinstance(block, ListBlock):
            items = [
                ListItem(_pdf_blocks(item, styles) or [PdfParagraph("&nbsp;", styles["body"])], leftIndent=12)
                for item in block.items
            ]
            flow.append(
                ListFlowable(
                    items,
                    bulletType="1" if block.ordered else "bullet",
                    bulletFontName=_fonts()["body"],
                    bulletFontSize=9,
                    leftIndent=14,
                    spaceAfter=8,
                )
            )
        elif isinstance(block, Table):
            width = max(len(block.head), *(len(row) for row in block.rows), 1)
            data: list[list[Any]] = []
            for column in range(width):
                data.append([])
            head = [PdfParagraph(_pdf_inlines(cell), styles["cell_head"]) for cell in block.head]
            head += [PdfParagraph("", styles["cell_head"])] * (width - len(head))
            rows = [head]
            for row in block.rows:
                cells = [PdfParagraph(_pdf_inlines(cell), styles["cell"]) for cell in row]
                cells += [PdfParagraph("", styles["cell"])] * (width - len(cells))
                rows.append(cells)
            available = 170 * mm
            table = PdfTable(rows, colWidths=[available / width] * width, hAlign="LEFT")
            table.setStyle(
                TableStyle(
                    [
                        ("GRID", (0, 0), (-1, -1), 0.4, colors.HexColor("#D8DCE3")),
                        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#F4F4F6")),
                        ("VALIGN", (0, 0), (-1, -1), "TOP"),
                        ("LEFTPADDING", (0, 0), (-1, -1), 4),
                        ("RIGHTPADDING", (0, 0), (-1, -1), 4),
                        ("TOPPADDING", (0, 0), (-1, -1), 3),
                        ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
                    ]
                )
            )
            flow.extend([table, Spacer(1, 8)])
        elif isinstance(block, Rule):
            flow.append(PdfParagraph("· · ·", styles["rule"]))
    return flow


def _pdf_image(url: str) -> Optional[Any]:
    from reportlab.lib.units import mm
    from reportlab.platypus import Image as PdfImage

    raw = _data_url_bytes(url)
    if raw is None:
        return None
    try:
        from PIL import Image as Picture

        with Picture.open(io.BytesIO(raw)) as picture:
            width, height = picture.size
        max_width = 165 * mm
        max_height = 130 * mm
        scale = min(max_width / width, max_height / height, 1.0)
        return PdfImage(io.BytesIO(raw), width=width * scale, height=height * scale)
    except Exception:
        return None


def document_pdf(document: ExportDocument) -> bytes:
    """The document as PDF bytes (ReportLab).

    A Unicode TrueType font is registered when the machine has one (the image
    installs DejaVu); without it the built-in Latin fonts still produce a file,
    but non-Latin text is not guaranteed to show.
    """
    from reportlab.lib.pagesizes import A4
    from reportlab.platypus import Paragraph as PdfParagraph, SimpleDocTemplate, Spacer

    styles = _pdf_styles()
    buffer = io.BytesIO()
    pdf = SimpleDocTemplate(
        buffer,
        pagesize=A4,
        leftMargin=20 * 2.83465,
        rightMargin=20 * 2.83465,
        topMargin=18 * 2.83465,
        bottomMargin=18 * 2.83465,
        title=document.title,
        author="Grid",
    )
    story: list[Any] = [
        PdfParagraph(xml_escape(document.title), styles["title"]),
    ]
    meta = ["Exported from Grid"]
    if document.created_at:
        meta.append(_stamp(document.created_at))
    if document.agent:
        meta.append(f"agent: {document.agent}")
    story.append(PdfParagraph(xml_escape(" · ".join(meta)), styles["meta"]))
    story.append(Spacer(1, 6))

    for message in document.messages:
        if message.kind == "continuation":
            story.append(PdfParagraph("— Continued —", styles["rule"]))
            continue
        story.append(PdfParagraph("You" if message.role == "user" else "Grid", styles["who"]))
        if message.timestamp and message.role == "assistant":
            story.append(PdfParagraph(_stamp(message.timestamp), styles["stamp"]))
        story.extend(_pdf_blocks(parse_markdown(message.text), styles))
        for image in message.images:
            flowable = _pdf_image(image)
            if flowable is not None:
                story.extend([flowable, Spacer(1, 6)])
        if message.interruption:
            story.append(PdfParagraph(f"Stopped: {xml_escape(message.interruption.replace('_', ' '))}", styles["note"]))

    def footer(canvas: Any, doc: Any) -> None:
        canvas.saveState()
        canvas.setFont(_fonts()["body"], 7)
        canvas.setFillColorRGB(0.55, 0.58, 0.62)
        canvas.drawRightString(A4[0] - 20 * 2.83465, 10 * 2.83465, f"Grid · {doc.page}")
        canvas.restoreState()

    pdf.build(story, onFirstPage=footer, onLaterPages=footer)
    return buffer.getvalue()


# --------------------------------------------------------------------------- #
# Files
# --------------------------------------------------------------------------- #


def filename(title: str, extension: str) -> str:
    """A safe download name from the chat's title, with a Unicode name kept."""
    cleaned = re.sub(r"[\\/:*?\"<>|\x00-\x1f]+", "-", title or "chat").strip(" .-")
    cleaned = re.sub(r"\s+", " ", cleaned)[:80] or "chat"
    return f"{cleaned}.{extension}"


def content_disposition(name: str) -> str:
    """RFC 6266/5987: an ASCII fallback plus the real name for a browser."""
    from urllib.parse import quote

    ascii_name = name.encode("ascii", "replace").decode("ascii").replace("?", "-")
    return f"attachment; filename=\"{ascii_name}\"; filename*=UTF-8''{quote(name)}"
