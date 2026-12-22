"""A fake Telegram Bot API, plugged into python-telegram-bot at the HTTP layer.

`FakeBotApi` is a `telegram.request.BaseRequest` which answers Bot API
calls with canned JSON, records all calls and serves file downloads, so
that the real PTB code (serialization, error handling, Application and
Updater) is exercised without network access.
"""

import asyncio
import inspect
import json
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from telegram.ext import ExtBot
from telegram.request import BaseRequest, RequestData

TOKEN = "123456:TEST-TOKEN"
BOT_ID = 123456
BOT_USER = {
    "id": BOT_ID,
    "is_bot": True,
    "first_name": "Bridge",
    "username": "bridge_bot",
    "can_join_groups": True,
    "can_read_all_group_messages": True,
    "supports_inline_queries": False,
}

type Handler = Callable[[dict[str, Any]], Any]


@dataclass
class ApiCall:
    """One recorded Bot API call."""

    method: str
    params: dict[str, Any]
    # Names of uploaded files (multipart parts)
    files: list[str] = field(default_factory=list)


class ApiFailure(Exception):
    """Raised by handlers to make the fake API return an error response."""

    def __init__(
        self,
        code: int,
        description: str,
        parameters: dict[str, Any] | None = None,
        raw: bytes | None = None,
    ) -> None:
        super().__init__(description)
        self.code = code
        self.description = description
        self.parameters = parameters
        # Raw response body, replacing the JSON error object
        self.raw = raw


class FakeBotApi(BaseRequest):
    """Fake Bot API endpoint answering with canned JSON."""

    def __init__(self) -> None:
        self.calls: list[ApiCall] = []
        # Custom handlers by method name, overriding the defaults
        self.handlers: dict[str, Handler] = {}
        # Pending one-shot failures by method name
        self.failures: dict[str, list[ApiFailure]] = {}
        # Updates returned by the next getUpdates calls
        self.updates: list[dict[str, Any]] = []
        # File contents by file_id
        self.files: dict[str, bytes] = {}
        self.next_message_id = 1000

    # BaseRequest interface

    @property
    def read_timeout(self) -> float | None:
        """Default read timeout."""
        return 1.0

    async def initialize(self) -> None:
        """Nothing to initialize."""

    async def shutdown(self) -> None:
        """Nothing to shut down."""

    async def do_request(
        self,
        url: str,
        method: str,
        request_data: RequestData | None = None,
        read_timeout: Any = None,
        write_timeout: Any = None,
        connect_timeout: Any = None,
        pool_timeout: Any = None,
    ) -> tuple[int, bytes]:
        """Answer one HTTP request."""
        if "/file/bot" in url:
            file_path = url.split("/file/bot", 1)[1].split("/", 1)[1]
            file_id = file_path.rsplit("/", 1)[-1].split(".", 1)[0]
            return 200, self.files[file_id]
        api_method = url.rsplit("/", 1)[-1]
        params = dict(request_data.parameters) if request_data else {}
        files = []
        if request_data is not None and request_data.contains_files:
            files = list(request_data.multipart_data)
        self.calls.append(ApiCall(api_method, params, files))
        pending = self.failures.get(api_method)
        try:
            if pending:
                raise pending.pop(0)
            result = await self._dispatch(api_method, params)
        except ApiFailure as exc:
            if exc.raw is not None:
                return exc.code, exc.raw
            body: dict[str, Any] = {
                "ok": False,
                "error_code": exc.code,
                "description": exc.description,
            }
            if exc.parameters:
                body["parameters"] = exc.parameters
            return exc.code, json.dumps(body).encode()
        return 200, json.dumps({"ok": True, "result": result}).encode()

    # Helpers for tests

    def fail(
        self,
        method: str,
        code: int,
        description: str,
        parameters: dict[str, Any] | None = None,
    ) -> None:
        """Make the next call of `method` fail."""
        self.failures.setdefault(method, []).append(
            ApiFailure(code, description, parameters)
        )

    def fail_raw(self, method: str, code: int, raw: bytes) -> None:
        """Make the next call of `method` return a raw response body."""
        self.failures.setdefault(method, []).append(ApiFailure(code, "", raw=raw))

    def calls_to(self, method: str) -> list[ApiCall]:
        """Return all recorded calls of `method`."""
        return [call for call in self.calls if call.method == method]

    def make_bot(self) -> ExtBot:
        """Return a bot using this fake API."""
        return ExtBot(TOKEN, request=self, get_updates_request=self)

    # Default behavior

    async def _dispatch(self, method: str, params: dict[str, Any]) -> Any:
        """Run the handler for `method`."""
        handler = self.handlers.get(method)
        if handler is not None:
            result = handler(params)
            if inspect.isawaitable(result):
                result = await result
            return result
        if method == "getMe":
            return BOT_USER
        if method == "getUpdates":
            return await self._get_updates(params)
        if method in ("deleteWebhook", "setMessageReaction", "deleteMessage"):
            return True
        if method == "getChat":
            return {
                "id": int(params["chat_id"]),
                "type": "supergroup",
                "title": "G",
                "accent_color_id": 0,
                "max_reaction_count": 11,
                "accepted_gift_types": {
                    "unlimited_gifts": False,
                    "limited_gifts": False,
                    "unique_gifts": False,
                    "premium_subscription": False,
                    "gifts_from_channels": False,
                },
            }
        if method == "getChatAdministrators":
            return []
        if method == "getChatMember":
            return {"status": "member", "user": BOT_USER}
        if method == "getFile":
            file_id = params["file_id"]
            return {
                "file_id": file_id,
                "file_unique_id": f"u{file_id}",
                "file_size": len(self.files[file_id]),
                "file_path": f"media/{file_id}.bin",
            }
        if method == "sendMediaGroup":
            return [self._message(params, media) for media in params["media"]]
        if method.startswith("send"):
            return self._message(params)
        if method in ("editMessageText", "editMessageCaption"):
            return self._message(params, message_id=params["message_id"])
        raise ApiFailure(404, f"Not Found: method {method} not faked")

    async def _get_updates(self, params: dict[str, Any]) -> list[dict[str, Any]]:
        """Return queued updates newer than the requested offset."""
        offset = params.get("offset", 0)
        updates = [u for u in self.updates if u["update_id"] >= offset]
        if not updates:
            # Emulate (a very short) long polling
            await asyncio.sleep(0.01)
        return updates

    def _message(
        self,
        params: dict[str, Any],
        media: dict[str, Any] | None = None,
        message_id: int | None = None,
    ) -> dict[str, Any]:
        """Return a message as Telegram would after a send call."""
        if message_id is None:
            self.next_message_id += 1
            message_id = self.next_message_id
        message: dict[str, Any] = {
            "message_id": message_id,
            "date": 1_700_000_000,
            "chat": {"id": int(params["chat_id"]), "type": "supergroup", "title": "G"},
            "from": {k: BOT_USER[k] for k in ("id", "is_bot", "first_name")},
        }
        if "text" in params:
            message["text"] = params["text"]
        source = media or params
        if "caption" in source:
            message["caption"] = source["caption"]
        return message
