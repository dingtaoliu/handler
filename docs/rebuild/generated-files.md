# Generated files: `write_file` and `share_file`

The shared MCP gateway exposes two tools to both native OpenAI and Codex
harnesses (`runtime/tools/files.py`). They replace the native harness's text-only
`write_file` and the CSV-only `write_spreadsheet`; the native harness keeps only
`list_files` and `read_file`.

## `write_file`

`write_file(path, format?, content?, sheets?, visibility="private", overwrite=false)`

| format | input | writer |
|---|---|---|
| `txt`, `md`, `html` | `content` | UTF-8 text (10 MiB cap) |
| `json` | `content` | must parse as JSON |
| `csv` | `sheets` (exactly one) | `spreadsheets.write_csv` |
| `xlsx` | `sheets` (1–20) | `spreadsheets.write_xlsx` (openpyxl) |
| `pdf` | `content` (Markdown) | `file_writer.render_pdf` (PyMuPDF Story) |

The format is inferred from the extension when omitted; when given, the path must
end in `.<format>`. A sheet is `{name, columns: [{key, heading, type,
number_format?}], rows}`. Types: text, number, boolean, ISO date; null/missing is
blank. `number_format` (an Excel format such as `#,##0.00`) applies to xlsx only.

Limits: 50,000 rows per file, 100 columns per sheet, 20 sheets, 20,000 characters
per text cell, 10 MiB for csv/xlsx/text; PDFs: 2 M source characters, 300 pages,
20 MiB. Unknown fields and invalid data fail without touching an existing file.
Writes stage to a temp file and publish atomically (`os.link` no-clobber, or
`os.replace` with `overwrite`). Symlink escapes are rejected. Generation runs in a
worker thread. The workspace storage limit applies (`ensure_workspace_room`).

**Spreadsheets.** Values are always written as computed values: openpyxl does not
calculate formulas, so a formula cell would read back empty in previews and
`read_file`. There is no formula option. Formula-looking text (`=`, `+`, `-`, `@`,
leading tab/newline) is literalized: CSV prefixes an apostrophe; xlsx writes a
string cell. The receipt reports `literalized_cells`. CSV keeps its UTF-8 BOM, CRLF
and standard quoting. xlsx gets a bold header row, frozen panes, an autofilter,
estimated column widths (CJK counted double), and `yyyy-mm-dd` for dates.

**PDF.** Markdown → HTML with markdown-it-py (CommonMark + tables, strikethrough;
raw HTML is escaped), then PyMuPDF's `Story` lays it out on A4 pages. Each page is
stamped `n / total`, and `subset_fonts()` is always called: CJK text uses MuPDF's
built-in fallback font, which is ~3.7 MB embedded whole and tens of KB subset.
Known limits: no collapsed borders, no column widths, a table's header row is not
repeated on each page, no images. WeasyPrint would give better CSS but needs Pango
and CJK fonts in the image; revisit only if these limits matter.

## Sharing

`visibility: "private"` (default) keeps the file in the run's workspace.
`"shared"`, or `share_file(path)` for any existing workspace file up to 25 MB (a
downloaded PO, a privately written report), also stores an immutable copy as a
durable artifact owned by the run's user (`ctx.acting_as or ctx.user_id`) in the
instance's FileStore (`artifacts/<random-id>/data` and `meta.json`). The receipt
then has `status: "shared"` and `artifact` (`id`, `filename`, `size`,
`content_type`). `share_file` takes the content type from the extension; anything
outside a safe list is `application/octet-stream`. Downloads are always served as
attachments.

- Unowned runs get `status: "generated"` and a note; no artifact is attributed to
  a user who didn't ask.
- Storage failure leaves the workspace file and returns a tool error.
- `file.write` and `file.share` are in the gateway's `INSIDE_ACTIONS`: they write
  the thread's own workspace and deliver only to the thread's own user, so they run
  unasked on untrusted (email, crontal) threads too.

## Delivery

`transcript_message` (run.py) adds a `file` block (`file_id`, `filename`,
`content_type`, `size`) to any successful tool result whose receipt is a shared
file, whatever the tool's name. The web app and Crontal web chat render these as
authenticated downloads (`/api/uploads/<id>` falls back to artifacts and checks
owner/admin).

`artifacts.run_attachments(transcript)` lists the run's file blocks; a completed
run puts them in `attachments` on both finished signals:

- the outbox `run.finished` domain event (channel sinks);
- the bus `run_finished` frame (stream followers such as Crontal's WeCom relay,
  dingtaoliu/hephaestus#71).

Channels: the Telegram sink sends each attachment with `sendDocument` after the
reply text, once per delivery, with the file's download link as the caption; a file
Telegram refuses or that is too large is sent as its link instead
([telegram.md](telegram.md)). Email (`mail_send`) already attaches workspace files.

## Download links (#11)

Every shared file also gets a one-click link that works without signing in
(`runtime/file_links.py`). The receipt carries `download_url` and
`link_expires_at`; the file block and `attachments` carry `url` and `expires_at`.
The tool descriptions tell the model to give only that exact link.

- **URL:** `<base>/f/<tenant>.<secret>`. `<base>` is `HANDLER_FILE_LINK_BASE`, else
  the tenant's Crontal origin (Crontal proxies `/f/<token>` to the Handler host,
  dingtaoliu/hephaestus#73), else `HANDLER_PUBLIC_URL`. No base: no link, and the
  receipt says so. The secret is 32 random bytes; the tenant prefix lets the host
  front (`tenancy/host.py`, `TenantHost._route`) route an unauthenticated request.
  It is the tenant's name, so a link shows which workspace it came from.
- **Storage:** table `file_links` in the tenant's store, created on first use
  (`token_hash` = SHA-256 of the whole token, `id`, `file_id`, `filename`,
  `created_by`, `thread_key`, `created_at`, `expires_at`, `revoked_at`,
  `download_count`, `last_downloaded_at`). The token itself is never stored. A
  sleeping registry tenant is woken only by a token whose hash is on file.
- **Expiry:** `HANDLER_FILE_LINK_DAYS` per tenant (default 7, clamped to 1–90, so a
  link never outlives the 90-day retention). Revoke: `POST
  /api/file-links/<id>/revoke` (the creator or an admin); `GET /api/file-links`
  lists the caller's links (an admin: all). The web app's Files tab lists them under
  "Shared links" with a Revoke button.
- **Routes:** `GET /f/<token>` is a small page (name, size, expiry, Download), so
  a chat app's link preview doesn't download the file; `GET /f/<token>/download`
  serves the bytes with `Content-Disposition: attachment`, `X-Content-Type-Options:
  nosniff`, `Cache-Control: private, no-store`, `Referrer-Policy: no-referrer`,
  `X-Robots-Tag: noindex`. Expired, revoked, unknown, or wrong-tenant tokens all get
  the same 404 page. Both are allowed on plans without the console.
- **Audit:** each download increments `download_count` and adds an audit entry
  (`tool=file_link`, `action=file.download`, link id, file id, IP from the first
  `X-Forwarded-For` hop, user agent). Page views and downloads are rate-limited
  to 30 per minute per client IP, per process.
