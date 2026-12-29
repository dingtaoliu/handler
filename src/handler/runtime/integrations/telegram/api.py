"""A small Telegram Bot API client (HTTPS JSON calls through httpx).

Only what the integration uses: getMe, getUpdates (long polling), sendMessage,
sendDocument (multipart upload), sendChatAction, getFile and file downloads. Every call opens its own client, so
nothing is left open between polls. The bot token is part of every URL: it is
never logged (httpx's request log lines are redacted by `_RedactToken`) and
never put into an error message.

`TRANSPORT` lets tests swap in an `httpx.MockTransport` (a fake Telegram).
"""

from __future__ import annotations

import logging
import re
from typing import Any

import httpx

API_URL = "https://api.telegram.org"
# Bot API downloads are limited to 20 MB; uploads.MAX_FILE_BYTES is the same.
MAX_UPLOAD_BYTES = 50 * 1024 * 1024  # sendDocument
MAX_CAPTION = 1024
TRANSPORT: httpx.AsyncBaseTransport | None = None

_TOKEN_IN_TEXT = re.compile(r"bot\d+:[A-Za-z0-9_-]+")


def redact(text: str) -> str:
    return _TOKEN_IN_TEXT.sub("bot<redacted>", text)


class _RedactToken(logging.Filter):
    """httpx logs each request's URL at INFO; the URL holds the bot token."""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            message = record.getMessage()
        except Exception:  # noqa: BLE001 - never break logging
            return True
        if "bot" in message:
            redacted = redact(message)
            if redacted != message:
                record.msg, record.args = redacted, ()
        return True


_FILTER = _RedactToken()
for _name in ("httpx", "httpcore"):
    if _FILTER not in logging.getLogger(_name).filters:
        logging.getLogger(_name).addFilter(_FILTER)


class TelegramError(Exception):
    """A failed Bot API call. `status` is None for network errors and timeouts."""

    def __init__(self, method: str, description: str, *, status: int | None = None,
                 retry_after: float | None = None) -> None:
        super().__init__(f"{method}: {redact(description)}"
                         + (f" (HTTP {status})" if status else ""))
        self.method = method
        self.description = redact(description)
        self.status = status
        self.retry_after = retry_after

    @property
    def retryable(self) -> bool:
        """Network errors, rate limits, conflicts and server errors may pass later;
        a bad request (400), a blocked bot (403) or a missing chat never do."""
        return self.status is None or self.status in (409, 429) or self.status >= 500

    @property
    def parse_error(self) -> bool:
        """sendMessage refused the formatting (send the text plain instead)."""
        text = self.description.lower()
        return self.status == 400 and ("parse entities" in text or "can't find end" in text
                                       or "unsupported start tag" in text)

    @property
    def unauthorized(self) -> bool:
        return self.status == 401  # a wrong or revoked token


class FileTooLarge(Exception):
    pass


class BotApi:
    def __init__(self, token: str, *, base_url: str = API_URL,
                 transport: httpx.AsyncBaseTransport | None = None,
                 timeout: float = 30.0) -> None:
        if not token:
            raise ValueError("a bot token is required")
        self._token = token
        self.base_url = base_url.rstrip("/")
        self.transport = transport if transport is not None else TRANSPORT
        self.timeout = timeout

    def _client(self, read_timeout: float) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            transport=self.transport,
            timeout=httpx.Timeout(read_timeout, connect=10.0))

    async def call(self, method: str, params: dict[str, Any] | None = None, *,
                   read_timeout: float | None = None,
                   files: dict[str, tuple[str, bytes, str]] | None = None) -> Any:
        """A Bot API call: JSON params, or with `files` a multipart upload whose
        params are sent as form fields."""
        url = f"{self.base_url}/bot{self._token}/{method}"
        try:
            async with self._client(read_timeout or self.timeout) as client:
                if files:
                    response = await client.post(
                        url, files=files,
                        data={k: str(v) for k, v in (params or {}).items()})
                else:
                    response = await client.post(url, json=params or {})
        except httpx.HTTPError as exc:
            raise TelegramError(method, f"{type(exc).__name__}: {exc}") from None
        try:
            body = response.json()
        except ValueError:
            raise TelegramError(method, f"not JSON: {response.text[:200]}",
                                status=response.status_code) from None
        if not isinstance(body, dict) or not body.get("ok"):
            body = body if isinstance(body, dict) else {}
            parameters = body.get("parameters") or {}
            raise TelegramError(
                method, str(body.get("description") or "request failed"),
                status=int(body.get("error_code") or response.status_code),
                retry_after=parameters.get("retry_after"))
        return body.get("result")

    async def get_me(self) -> dict[str, Any]:
        return await self.call("getMe")

    async def get_updates(self, offset: int | None, timeout: int) -> list[dict[str, Any]]:
        params: dict[str, Any] = {"timeout": timeout,
                                  "allowed_updates": ["message", "callback_query"]}
        if offset is not None:
            params["offset"] = offset
        return await self.call("getUpdates", params, read_timeout=timeout + 15.0) or []

    async def send_message(self, chat_id: int | str, text: str,
                           parse_mode: str | None = None,
                           buttons: list[list[dict[str, str]]] | None = None
                           ) -> dict[str, Any]:
        params: dict[str, Any] = {"chat_id": chat_id, "text": text,
                                  "link_preview_options": {"is_disabled": True}}
        if parse_mode:
            params["parse_mode"] = parse_mode
        if buttons:
            params["reply_markup"] = {"inline_keyboard": buttons}
        return await self.call("sendMessage", params)

    async def send_document(self, chat_id: int | str, filename: str, data: bytes,
                            content_type: str = "application/octet-stream",
                            caption: str = "") -> dict[str, Any]:
        """Upload a file as a document (up to MAX_UPLOAD_BYTES); FileTooLarge past it."""
        if len(data) > MAX_UPLOAD_BYTES:
            raise FileTooLarge(f"over {MAX_UPLOAD_BYTES} bytes")
        params: dict[str, Any] = {"chat_id": chat_id}
        if caption:
            params["caption"] = caption[:MAX_CAPTION]
        return await self.call("sendDocument", params, read_timeout=120.0,
                               files={"document": (filename, data, content_type)})

    async def edit_message_text(self, chat_id: int | str, message_id: int, text: str,
                                parse_mode: str | None = None) -> None:
        """Replace a message's text; no reply_markup, so its buttons go away."""
        params: dict[str, Any] = {"chat_id": chat_id, "message_id": message_id,
                                  "text": text, "link_preview_options": {"is_disabled": True}}
        if parse_mode:
            params["parse_mode"] = parse_mode
        await self.call("editMessageText", params)

    async def answer_callback_query(self, callback_query_id: str, text: str = "") -> None:
        params: dict[str, Any] = {"callback_query_id": callback_query_id}
        if text:
            params["text"] = text[:200]
        await self.call("answerCallbackQuery", params)

    async def send_chat_action(self, chat_id: int | str, action: str = "typing") -> None:
        await self.call("sendChatAction", {"chat_id": chat_id, "action": action})

    async def get_file(self, file_id: str) -> dict[str, Any]:
        return await self.call("getFile", {"file_id": file_id})

    async def download(self, file_path: str, max_bytes: int) -> bytes:
        """The file's bytes; FileTooLarge past `max_bytes` (stops reading there)."""
        url = f"{self.base_url}/file/bot{self._token}/{file_path}"
        chunks: list[bytes] = []
        size = 0
        try:
            async with self._client(60.0) as client:
                async with client.stream("GET", url) as response:
                    if response.status_code != 200:
                        raise TelegramError("download", "file download failed",
                                            status=response.status_code)
                    async for chunk in response.aiter_bytes():
                        size += len(chunk)
                        if size > max_bytes:
                            raise FileTooLarge(f"over {max_bytes} bytes")
                        chunks.append(chunk)
        except httpx.HTTPError as exc:
            raise TelegramError("download", f"{type(exc).__name__}: {exc}") from None
        return b"".join(chunks)
