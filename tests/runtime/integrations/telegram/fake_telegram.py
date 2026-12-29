"""A fake Telegram Bot API behind an httpx.MockTransport (no network)."""
from __future__ import annotations

import json
import re
from typing import Any

import httpx

TOKEN = "123456:TEST-token_abc"


class FakeTelegram:
    def __init__(self, token: str = TOKEN) -> None:
        self.token = token
        self.updates: list[dict[str, Any]] = []
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.files: dict[str, tuple[str, bytes]] = {}  # file_id -> (file_path, bytes)
        self.failures: dict[str, list[tuple[int, str, float | None]]] = {}
        self.reject_html = False
        self.ignore_offset = False  # serve every update again (a replay)
        self._update_id = 100
        self._message_id = 1

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handle)

    # ── scripting ──────────────────────────────────────────────────────────

    def message(self, text: str | None = "hello", *, user: int = 111,
                chat: int | None = None, chat_type: str = "private",
                username: str = "danny_tg", **extra: Any) -> dict[str, Any]:
        self._update_id += 1
        self._message_id += 1
        message: dict[str, Any] = {
            "message_id": self._message_id, "date": 1764460800,
            "from": {"id": user, "is_bot": False, "first_name": "D", "username": username},
            "chat": {"id": chat if chat is not None else user, "type": chat_type},
            **extra}
        if text is not None:
            message["text"] = text
        update = {"update_id": self._update_id, "message": message}
        self.updates.append(update)
        return update

    def callback(self, data: str, *, message_id: int | None, user: int = 111,
                 chat: int | None = None) -> dict[str, Any]:
        """A button press on one of the bot's messages."""
        self._update_id += 1
        update = {"update_id": self._update_id, "callback_query": {
            "id": f"cq{self._update_id}", "data": data,
            "from": {"id": user, "is_bot": False, "first_name": "D"},
            "message": {"message_id": message_id,
                        "chat": {"id": chat if chat is not None else user,
                                 "type": "private"}}}}
        self.updates.append(update)
        return update

    def prompts(self) -> list[dict[str, Any]]:
        """Messages sent with buttons, with the message id they got."""
        return [params for params in self.sent if params.get("reply_markup")]

    def add_file(self, file_id: str, data: bytes, path: str = "photos/file_1.jpg") -> None:
        self.files[file_id] = (path, data)

    def fail(self, method: str, status: int, description: str,
             retry_after: float | None = None) -> None:
        self.failures.setdefault(method, []).append((status, description, retry_after))

    def methods(self, name: str) -> list[dict[str, Any]]:
        return [params for method, params in self.calls if method == name]

    @property
    def sent(self) -> list[dict[str, Any]]:
        return self.methods("sendMessage")

    # ── the API ────────────────────────────────────────────────────────────

    @staticmethod
    def _ok(result: Any) -> httpx.Response:
        return httpx.Response(200, json={"ok": True, "result": result})

    @staticmethod
    def _error(status: int, description: str, retry_after: float | None = None):
        body: dict[str, Any] = {"ok": False, "error_code": status, "description": description}
        if retry_after is not None:
            body["parameters"] = {"retry_after": retry_after}
        return httpx.Response(status, json=body)

    def handle(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.startswith("/file/bot"):
            token, _, file_path = path.removeprefix("/file/bot").partition("/")
            if token != self.token:
                return httpx.Response(401)
            for stored_path, data in self.files.values():
                if stored_path == file_path:
                    return httpx.Response(200, content=data)
            return httpx.Response(404)
        match = re.fullmatch(r"/bot(?P<token>[^/]+)/(?P<method>\w+)", path)
        assert match, path
        if match["token"] != self.token:
            return self._error(401, "Unauthorized")
        method = match["method"]
        if request.headers.get("content-type", "").startswith("multipart/form-data"):
            params = _multipart(request)
        else:
            params = json.loads(request.content or b"{}")
        self.calls.append((method, params))
        if self.failures.get(method):
            return self._error(*self.failures[method].pop(0))
        if method == "getMe":
            return self._ok({"id": 42, "is_bot": True, "username": "handler_test_bot"})
        if method == "getUpdates":
            offset = params.get("offset")
            if offset is not None and not self.ignore_offset:
                self.updates = [u for u in self.updates if u["update_id"] >= offset]
            return self._ok(list(self.updates))
        if method == "sendMessage":
            if self.reject_html and params.get("parse_mode"):
                return self._error(400, "Bad Request: can't parse entities: unexpected end tag")
            self._message_id += 1
            params["message_id"] = self._message_id  # recorded for the tests
            return self._ok({"message_id": self._message_id})
        if method in ("editMessageText", "answerCallbackQuery"):
            return self._ok(True)
        if method == "sendDocument":
            self._message_id += 1
            params["message_id"] = self._message_id
            return self._ok({"message_id": self._message_id})
        if method == "sendChatAction":
            return self._ok(True)
        if method == "getFile":
            file_id = params["file_id"]
            if file_id not in self.files:
                return self._error(400, "Bad Request: invalid file_id")
            file_path, data = self.files[file_id]
            return self._ok({"file_id": file_id, "file_path": file_path,
                             "file_size": len(data)})
        return self._error(404, "Not Found")


def _multipart(request: httpx.Request) -> dict[str, Any]:
    """Form fields as strings; a file field as {"filename", "content_type", "data"}."""
    from email.parser import BytesParser
    from email.policy import HTTP

    head = f"Content-Type: {request.headers['content-type']}\r\n\r\n".encode()
    message = BytesParser(policy=HTTP).parsebytes(head + request.read())
    params: dict[str, Any] = {}
    for part in message.iter_parts():
        name = part.get_param("name", header="content-disposition")
        filename = part.get_filename()
        data = part.get_payload(decode=True)
        if filename is not None:
            params[name] = {"filename": filename, "content_type": part.get_content_type(),
                            "data": data}
        else:
            params[name] = data.decode()
    return params
