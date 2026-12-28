"""Markdown (as the agent writes it) to Telegram messages.

Telegram's HTML parse mode is the forgiving one: only `<`, `>` and `&` need
escaping, and it has bold, italic, strike, code, pre and links. `to_html`
converts the common Markdown the agent produces (headings, bold, italics, inline
code, code fences, links, bullet lists, and table rows that wrap). When Telegram
rejects the formatting, the sender strips the HTML and keeps link destinations.

Telegram's limit is 4096 characters per message, counted in UTF-16 code units
after parsing. Sources are cut at line boundaries (a code fence cut in two is
closed and reopened) so that both the HTML and the plain source fit.
"""

from __future__ import annotations

import html
import re
from html.parser import HTMLParser

MAX_MESSAGE = 4096
SOURCE_LIMIT = 3800  # source characters per chunk before conversion

_FENCE = re.compile(r"^\s*```(.*)$")
_HEADING = re.compile(r"^\s{0,3}#{1,6}\s+(.*?)\s*#*\s*$")
_BULLET = re.compile(r"^(\s*)[-*+]\s+(.*)$")
_TABLE_ROW = re.compile(r"^\s*\|.*\|\s*$")
_TABLE_DIVIDER = re.compile(r"^\s*\|(?:\s*:?-+:?\s*\|)+\s*$")
_TABLE_PIPE = re.compile(r"(?<!\\)\|")
_INLINE_CODE = re.compile(r"(`+)(.+?)\1", re.S)
_LINK = re.compile(r"\[([^\]\n]+)\]\((https?://[^\s)]+)\)")
_BOLD = re.compile(r"\*\*(?=\S)(.+?)(?<=\S)\*\*|__(?=\S)(.+?)(?<=\S)__")
_ITALIC = re.compile(r"(?<![\w*])\*(?=\S)([^*\n]+?)(?<=\S)\*(?![\w*])")
_STRIKE = re.compile(r"~~(?=\S)(.+?)(?<=\S)~~")


def utf16_len(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2


def _escape(text: str) -> str:
    return html.escape(text, quote=False)


def _inline(text: str) -> str:
    """One line's inline Markdown as Telegram HTML."""
    out: list[str] = []
    last = 0
    for match in _INLINE_CODE.finditer(text):
        out.append(_spans(text[last:match.start()]))
        out.append(f"<code>{_escape(match.group(2).strip())}</code>")
        last = match.end()
    out.append(_spans(text[last:]))
    return "".join(out)


def _spans(text: str) -> str:
    links: list[str] = []

    def keep_link(match: re.Match) -> str:
        url = html.escape(match.group(2), quote=True)
        links.append(f'<a href="{url}">{_spans(match.group(1))}</a>')
        return f"\x00{len(links) - 1}\x00"

    text = _LINK.sub(keep_link, text)
    text = _escape(text)
    text = _BOLD.sub(lambda m: f"<b>{m.group(1) or m.group(2)}</b>", text)
    text = _ITALIC.sub(r"<i>\1</i>", text)
    text = _STRIKE.sub(r"<s>\1</s>", text)
    return re.sub(r"\x00(\d+)\x00", lambda m: links[int(m.group(1))], text)


def to_html(markdown: str) -> str:
    out: list[str] = []
    code: list[str] | None = None
    language = ""

    for line in markdown.split("\n"):
        fence = _FENCE.match(line)
        if code is not None:
            if fence and not fence.group(1).strip():
                attr = f' class="language-{_escape(language)}"' if language else ""
                out.append(f"<pre><code{attr}>" + _escape("\n".join(code)) + "</code></pre>")
                code = None
            else:
                code.append(line)
            continue
        if fence:
            code, language = [], re.sub(r"[^\w+-]", "", fence.group(1).strip())
            continue
        if _TABLE_ROW.match(line):
            if not _TABLE_DIVIDER.fullmatch(line):
                cells = _TABLE_PIPE.split(line.strip()[1:-1])
                out.append(" · ".join(_inline(cell.strip().replace(r"\|", "|")) for cell in cells))
            continue
        if heading := _HEADING.match(line):
            out.append(f"<b>{_inline(heading.group(1))}</b>")
        elif bullet := _BULLET.match(line):
            out.append(f"{bullet.group(1)}• {_inline(bullet.group(2))}")
        else:
            out.append(_inline(line))
    if code is not None:  # an unclosed fence: still preformatted
        out.append("<pre>" + _escape("\n".join(code)) + "</pre>")
    return "\n".join(out)


class _PlainText(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self.link: str | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "a":
            self.link = dict(attrs).get("href")

    def handle_endtag(self, tag: str) -> None:
        if tag == "a" and self.link:
            self.parts.append(f" ({self.link})")
            self.link = None

    def handle_data(self, data: str) -> None:
        self.parts.append(data)


def plain_text(markup: str) -> str:
    parser = _PlainText()
    parser.feed(markup)
    parser.close()
    return "".join(parser.parts)


def split_source(text: str, limit: int = SOURCE_LIMIT) -> list[str]:
    """Cut Markdown into pieces of at most `limit` characters at line breaks (a
    longer line is cut hard); a code fence cut in two is closed at the end of one
    piece and reopened at the start of the next."""
    pieces: list[str] = []
    current: list[str] = []
    size = 0
    fence: str | None = None  # the opening fence line while inside a code block
    budget = limit - 4  # room for a closing fence

    def has_content() -> bool:
        return any(line.strip() for line in current[1 if fence is not None else 0:])

    def flush() -> None:
        nonlocal current, size
        if has_content():
            pieces.append("\n".join(current + (["```"] if fence is not None else [])))
        current = [fence] if fence is not None else []
        size = len(fence) + 1 if fence is not None else 0

    for line in text.split("\n"):
        while size + len(line) + 1 > budget:
            if has_content():
                flush()
                continue
            room = max(1, budget - size - 1)
            current.append(line[:room])
            size += room + 1
            line = line[room:]
            flush()
        current.append(line)
        size += len(line) + 1
        if _FENCE.match(line):
            fence = None if fence is not None else line.strip()
    if has_content():
        pieces.append("\n".join(current + (["```"] if fence is not None else [])))
    return pieces


def chunks(text: str, limit: int = SOURCE_LIMIT) -> list[tuple[str, str]]:
    """(plain source, HTML) pairs, each within Telegram's message limit."""
    out: list[tuple[str, str]] = []
    for piece in split_source(text.strip(), limit):
        converted = to_html(piece)
        if utf16_len(converted) <= MAX_MESSAGE and utf16_len(piece) <= MAX_MESSAGE:
            out.append((piece, converted))
        elif limit > 500:
            out.extend(chunks(piece, limit // 2))
        else:  # pathological (e.g. a line of astral characters): plain, hard cut
            for start in range(0, len(piece), 1000):
                part = piece[start:start + 1000]
                out.append((part, _escape(part)))
    return out
