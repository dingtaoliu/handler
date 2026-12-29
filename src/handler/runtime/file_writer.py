"""General file output for the `write_file` tool: text, CSV, xlsx and PDF.

Every writer is CPU-bound and synchronous (call it in a worker thread), confines
the path to the workspace, validates everything before writing, caps its output
and publishes atomically (spreadsheets.publish). The receipt is compact: no
content, just the path, type, size and a few counts.
"""
from __future__ import annotations

import io
import json
from pathlib import Path
from typing import Any

from . import spreadsheets
from .spreadsheets import confined_target, publish, receipt

CONTENT_TYPES = {
    "txt": "text/plain",
    "md": "text/markdown",
    "json": "application/json",
    "html": "text/html",
    "csv": "text/csv",
    "xlsx": spreadsheets.XLSX_TYPE,
    "pdf": "application/pdf",
}
TEXT_FORMATS = ("txt", "md", "json", "html")
FORMATS = tuple(CONTENT_TYPES)
MAX_TEXT_BYTES = 10 * 1024 * 1024
MAX_PDF_SOURCE_CHARS = 2_000_000
MAX_PDF_PAGES = 300
MAX_PDF_BYTES = 20 * 1024 * 1024

PDF_CSS = """
body { font-family: sans-serif; font-size: 10.5pt; line-height: 1.4; }
h1 { font-size: 18pt; margin: 0 0 8pt 0; }
h2 { font-size: 14pt; margin: 12pt 0 6pt 0; }
h3 { font-size: 12pt; margin: 10pt 0 4pt 0; }
p, ul, ol { margin: 0 0 6pt 0; }
table { border: 1px solid #999; margin: 4pt 0 8pt 0; }
th { background-color: #eeeeee; font-weight: bold; }
th, td { border: 1px solid #999; padding: 2pt 4pt; }
code, pre { font-family: monospace; font-size: 9pt; }
pre { background-color: #f4f4f4; padding: 4pt; }
blockquote { color: #555; margin-left: 12pt; }
"""


def infer_format(path: str, fmt: str | None) -> str:
    suffix = Path(path).suffix.lower().lstrip(".")
    if fmt is None:
        if suffix not in CONTENT_TYPES:
            raise ValueError(f"cannot infer the format from {path!r}; set format to one of "
                             + ", ".join(FORMATS))
        return suffix
    if fmt not in CONTENT_TYPES:
        raise ValueError("format must be one of " + ", ".join(FORMATS))
    if suffix != fmt:
        raise ValueError(f"a {fmt} file's path must end in .{fmt}")
    return fmt


def write_file(workspace: Path, path: str, *, format: str | None = None,
               content: str | None = None, sheets: list[dict] | None = None,
               overwrite: bool = False) -> dict:
    fmt = infer_format(path, format)
    if fmt in ("csv", "xlsx"):
        if sheets is None or content is not None:
            raise ValueError(f"{fmt} takes sheets (not content)")
        if fmt == "csv":
            if not isinstance(sheets, list) or len(sheets) != 1 or not isinstance(sheets[0], dict):
                raise ValueError("csv takes exactly one sheet; use xlsx for several")
            sheet = sheets[0]
            if set(sheet) - {"name", "columns", "rows"}:
                raise ValueError("sheets require name, columns and rows")
            result = spreadsheets.write_csv(workspace, path, sheet.get("columns"),
                                            sheet.get("rows"), overwrite=overwrite)
        else:
            result = spreadsheets.write_xlsx(workspace, path, sheets, overwrite=overwrite)
        return {"format": fmt, **result}
    if sheets is not None or not isinstance(content, str):
        raise ValueError(f"{fmt} takes content (a string), not sheets")
    if "\0" in content:
        raise ValueError("content must not contain NUL characters")
    root, target = confined_target(workspace, path, "." + fmt)
    extra: dict[str, Any] = {}
    if fmt == "pdf":
        data, pages = render_pdf(content)
        extra["pages"] = pages
    else:
        if fmt == "json":
            try:
                json.loads(content)
            except ValueError as exc:
                raise ValueError(f"content is not valid JSON: {exc}") from None
        data = content.encode("utf-8")
        if len(data) > MAX_TEXT_BYTES:
            raise ValueError(f"content exceeds {MAX_TEXT_BYTES} bytes")
    publish(target, data, overwrite=overwrite)
    return {"format": fmt, **receipt(root, target, data, CONTENT_TYPES[fmt], **extra)}


def markdown_html(markdown: str) -> str:
    """Markdown → HTML (CommonMark + tables, strikethrough); raw HTML is escaped."""
    from markdown_it import MarkdownIt

    return MarkdownIt("commonmark", {"html": False}).enable(["table", "strikethrough"]) \
        .render(markdown)


def render_pdf(markdown: str) -> tuple[bytes, int]:
    """A4 PDF from Markdown, with page numbers and subset fonts (CJK included).

    PyMuPDF's Story lays the HTML out across pages. Known limits: no collapsed
    borders or column widths, and a table's header row is not repeated per page.
    """
    import pymupdf

    if len(markdown) > MAX_PDF_SOURCE_CHARS:
        raise ValueError(f"PDF content exceeds {MAX_PDF_SOURCE_CHARS} characters")
    if not markdown.strip():
        raise ValueError("PDF content is empty")
    html = markdown_html(markdown)
    mediabox = pymupdf.paper_rect("a4")
    where = mediabox + (54, 54, -54, -64)
    buffer = io.BytesIO()
    try:
        story = pymupdf.Story(html=html, user_css=PDF_CSS)
        writer = pymupdf.DocumentWriter(buffer)
        more, pages = 1, 0
        while more:
            if pages >= MAX_PDF_PAGES:
                writer.close()
                raise ValueError(f"PDF would exceed {MAX_PDF_PAGES} pages; shorten the content")
            device = writer.begin_page(mediabox)
            more, _ = story.place(where)
            story.draw(device)
            writer.end_page()
            pages += 1
        writer.close()
        doc = pymupdf.open("pdf", buffer.getvalue())
        try:
            for number, page in enumerate(doc, 1):
                label = f"{number} / {pages}"
                width = pymupdf.get_text_length(label, fontname="helv", fontsize=9)
                page.insert_text(((mediabox.width - width) / 2, mediabox.height - 32), label,
                                 fontname="helv", fontsize=9, color=(0.4, 0.4, 0.4))
            # Without subsetting a CJK PDF embeds the whole fallback font (~3.7 MB).
            doc.subset_fonts()
            data = doc.tobytes(garbage=3, deflate=True)
        finally:
            doc.close()
    except ValueError:
        raise
    except Exception as exc:  # noqa: BLE001 - MuPDF errors become a tool error
        raise ValueError(f"could not render the PDF: {exc}") from exc
    if len(data) > MAX_PDF_BYTES:
        raise ValueError(f"PDF exceeds {MAX_PDF_BYTES} bytes; shorten the content")
    return data, pages
