"""Fake signal-cli JSON-RPC daemon for tests.

The fake speaks newline delimited JSON-RPC 2.0 over TCP like
`signal-cli daemon --tcp ... --receive-mode manual` in multi-account mode:

- per-account methods need an `account` param (or exactly one account)
- `subscribeReceive` returns a subscription ID; incoming messages are then
  pushed as `receive` notifications with
  `params = {"subscription": id, "result": {"account": ..., "envelope": ...}}`
- errors use the signal-cli error codes (-1 user error, -3 IO error,
  -5 rate limit, -326xx JSON-RPC errors)

Tests inject messages with `push_envelope()`, inspect received requests via
`requests` and inject failures via `fail_next()`. The server only binds to
127.0.0.1 on an ephemeral port.
"""

import asyncio
import base64
import itertools
import json
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

ACCOUNT = "+4915100000001"
ACCOUNT_UUID = "11111111-1111-4111-8111-111111111111"
ALICE_NUMBER = "+4915100000002"
ALICE_UUID = "22222222-2222-4222-8222-222222222222"
BOB_NUMBER = "+4915100000003"
BOB_UUID = "33333333-3333-4333-8333-333333333333"
GROUP_ID = "Z3JvdXAtaWQtMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDA="

USER_ERROR = -1
IO_ERROR = -3
RATELIMIT_ERROR = -5
INVALID_REQUEST = -32600
METHOD_NOT_FOUND = -32601
INVALID_PARAMS = -32602

# Methods which do not need an account param
MULTI_ACCOUNT_METHODS = frozenset(
    {"version", "listAccounts", "subscribeReceive", "unsubscribeReceive"}
)
# Methods which always need an explicit account param
REGISTRATION_METHODS = frozenset({"register", "verify"})

type Handler = Callable[[dict[str, Any]], Any]


class FakeRpcError(Exception):
    """Raised by handlers to produce a JSON-RPC error response."""

    def __init__(self, code: int, message: str, data: Any = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.data = data


@dataclass(slots=True)
class _Failure:
    """A queued failure for the next call of a method."""

    code: int
    message: str
    data: Any = None


@dataclass
class FakeSignalCli:
    """Fake signal-cli JSON-RPC daemon (multi-account mode)."""

    accounts: dict[str, str] = field(default_factory=lambda: {ACCOUNT: ACCOUNT_UUID})
    # Attachment ID -> raw data, served by getAttachment
    attachments: dict[str, bytes] = field(default_factory=dict)
    # (packId, stickerId) -> raw data, served by getSticker
    stickers: dict[tuple[str, int], bytes] = field(default_factory=dict)
    groups: list[dict[str, Any]] = field(default_factory=list)
    # All received requests (parsed JSON), in order
    requests: list[dict[str, Any]] = field(default_factory=list)
    # Seconds to wait before answering, per method
    delays: dict[str, float] = field(default_factory=dict)
    # Methods which never get an answer
    silent: set[str] = field(default_factory=set)
    # Envelopes pushed right before answering unsubscribeReceive
    in_flight: list[dict[str, Any]] = field(default_factory=list)
    host: str = "127.0.0.1"
    port: int = 0
    _server: asyncio.Server | None = None
    _writers: list[asyncio.StreamWriter] = field(default_factory=list)
    _subscriptions: dict[asyncio.StreamWriter, list[int]] = field(default_factory=dict)
    _failures: dict[str, list[_Failure]] = field(default_factory=dict)
    _handlers: dict[str, Handler] = field(default_factory=dict)
    _sub_ids: itertools.count = field(default_factory=itertools.count)
    _timestamps: itertools.count = field(
        default_factory=lambda: itertools.count(1_700_000_000_000)
    )
    _tasks: set[asyncio.Task] = field(default_factory=set)
    connections: int = 0
    subscribed: asyncio.Event = field(default_factory=asyncio.Event)

    def __post_init__(self) -> None:
        """Register the default method handlers."""
        self._handlers.update(
            {
                "version": lambda p: {"version": "0.13.99"},
                "listAccounts": self._list_accounts,
                "subscribeReceive": None,  # handled per connection
                "unsubscribeReceive": None,  # handled per connection
                "send": self._send,
                "sendReaction": self._send,
                "remoteDelete": self._send,
                "getAttachment": self._get_attachment,
                "getSticker": self._get_sticker,
                "listGroups": lambda p: self.groups,
                "register": lambda p: {},
                "verify": lambda p: {},
            }
        )

    ### Server control

    async def start(self) -> None:
        """Start listening on 127.0.0.1 (ephemeral port)."""
        self._server = await asyncio.start_server(
            self._handle_client, self.host, self.port, limit=2**26
        )
        self.port = self._server.sockets[0].getsockname()[1]

    async def stop(self) -> None:
        """Stop the server and close all client connections."""
        await self.drop_connections()
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()
            self._server = None
        for task in list(self._tasks):
            task.cancel()

    async def drop_connections(self) -> None:
        """Close all client connections (simulates a daemon restart)."""
        for writer in list(self._writers):
            writer.close()
        self._writers.clear()
        self._subscriptions.clear()
        self.subscribed.clear()

    def set_handler(self, method: str, handler: Handler) -> None:
        """Override the handler of `method`."""
        self._handlers[method] = handler

    def fail_next(self, method: str, code: int, message: str, data: Any = None) -> None:
        """Make the next call of `method` fail with the given error."""
        self._failures.setdefault(method, []).append(_Failure(code, message, data))

    def subscription_count(self) -> int:
        """Return the number of active subscriptions over all connections."""
        return sum(len(ids) for ids in self._subscriptions.values())

    def calls(self, method: str) -> list[dict[str, Any]]:
        """Return the params of all received calls of `method`."""
        return [
            r.get("params") or {} for r in self.requests if r.get("method") == method
        ]

    ### Notifications

    async def push_envelope(
        self, envelope: dict[str, Any], account: str = ACCOUNT, **extra: Any
    ) -> None:
        """Send a `receive` notification to all subscribed connections."""
        result = {"account": account, "envelope": envelope, **extra}
        for writer, sub_ids in list(self._subscriptions.items()):
            for sub_id in sub_ids:
                await self._write(
                    writer,
                    {
                        "jsonrpc": "2.0",
                        "method": "receive",
                        "params": {"subscription": sub_id, "result": result},
                    },
                )

    async def push_raw(self, line: bytes) -> None:
        """Send a raw line to all connections."""
        for writer in list(self._writers):
            writer.write(line)
            await writer.drain()

    ### Implementation

    async def _handle_client(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        """Serve one client connection."""
        self.connections += 1
        self._writers.append(writer)
        try:
            while line := await reader.readline():
                request = json.loads(line)
                self.requests.append(request)
                task = asyncio.create_task(self._answer(writer, request))
                self._tasks.add(task)
                task.add_done_callback(self._tasks.discard)
        except ConnectionError, asyncio.IncompleteReadError:
            pass
        finally:
            if writer in self._writers:
                self._writers.remove(writer)
            self._subscriptions.pop(writer, None)
            writer.close()

    async def _answer(self, writer: asyncio.StreamWriter, request: dict) -> None:
        """Answer a single request."""
        method = request["method"]
        req_id = request.get("id")
        params = dict(request.get("params") or {})
        if method in self.delays:
            await asyncio.sleep(self.delays[method])
        if method in self.silent:
            return
        if method == "unsubscribeReceive":
            # like signal-cli: envelopes being processed by the receive
            # thread are delivered before the unsubscribe call returns
            while self.in_flight:
                await self.push_envelope(self.in_flight.pop(0))
        try:
            result = self._dispatch(writer, method, params)
            response = {"jsonrpc": "2.0", "id": req_id, "result": result}
        except FakeRpcError as e:
            response = {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": e.code, "message": e.message, "data": e.data},
            }
        await self._write(writer, response)

    def _dispatch(self, writer: asyncio.StreamWriter, method: str, params: dict) -> Any:
        """Run the handler for `method`, applying failures and checks."""
        if method not in self._handlers:
            raise FakeRpcError(METHOD_NOT_FOUND, "Method not implemented")
        failures = self._failures.get(method)
        if failures:
            failure = failures.pop(0)
            raise FakeRpcError(failure.code, failure.message, failure.data)
        account = params.pop("account", None)
        if method in REGISTRATION_METHODS:
            if account is None:
                raise FakeRpcError(INVALID_PARAMS, "Method requires account parameter")
        elif method not in MULTI_ACCOUNT_METHODS:
            if account is not None and account not in self.accounts:
                raise FakeRpcError(INVALID_PARAMS, "Specified account does not exist")
            if account is None and len(self.accounts) != 1:
                raise FakeRpcError(
                    INVALID_PARAMS, "Method requires valid account parameter"
                )
        if method == "subscribeReceive":
            sub_id = next(self._sub_ids)
            self._subscriptions.setdefault(writer, []).append(sub_id)
            self.subscribed.set()
            return sub_id
        if method == "unsubscribeReceive":
            if "subscription" not in params:
                raise FakeRpcError(
                    INVALID_PARAMS,
                    "Missing subscription parameter with subscription id",
                )
            sub_ids = self._subscriptions.get(writer, [])
            if params["subscription"] not in sub_ids:
                raise FakeRpcError(INVALID_PARAMS, "Unknown subscription id")
            sub_ids.remove(params["subscription"])
            return None
        return self._handlers[method](params)

    async def _write(self, writer: asyncio.StreamWriter, message: dict) -> None:
        """Write one JSON message line."""
        if writer.is_closing():
            return
        writer.write(json.dumps(message).encode() + b"\n")
        try:
            await writer.drain()
        except ConnectionError:
            pass

    def _list_accounts(self, params: dict) -> list[dict[str, str]]:
        """Handle listAccounts."""
        return [{"number": n, "aci": u} for n, u in self.accounts.items()]

    def _send(self, params: dict) -> dict[str, Any]:
        """Handle send, sendReaction and remoteDelete."""
        group_id = params.get("groupId")
        if group_id is not None and group_id not in {g["id"] for g in self.groups}:
            if self.groups:
                raise FakeRpcError(USER_ERROR, "Group not found")
        return {
            "timestamp": next(self._timestamps),
            "results": [
                {
                    "recipientAddress": {"uuid": ALICE_UUID, "number": ALICE_NUMBER},
                    "groupId": group_id,
                    "type": "SUCCESS",
                }
            ],
        }

    def _get_attachment(self, params: dict) -> dict[str, str]:
        """Handle getAttachment."""
        try:
            data = self.attachments[params["id"]]
        except KeyError:
            raise FakeRpcError(USER_ERROR, "Attachment file not found") from None
        return {"data": base64.b64encode(data).decode()}

    def _get_sticker(self, params: dict) -> dict[str, str]:
        """Handle getSticker."""
        try:
            data = self.stickers[(params["packId"], params["stickerId"])]
        except KeyError:
            raise FakeRpcError(USER_ERROR, "Sticker not found") from None
        return {"data": base64.b64encode(data).decode()}


### Envelope builders


def envelope(
    *,
    source_number: str | None = ALICE_NUMBER,
    source_uuid: str | None = ALICE_UUID,
    source_name: str | None = "Alice",
    timestamp: int = 1_700_000_100_000,
    **content: Any,
) -> dict[str, Any]:
    """Build an envelope like signal-cli's JsonMessageEnvelope."""
    env = {
        "source": source_number or source_uuid,
        "sourceNumber": source_number,
        "sourceUuid": source_uuid,
        "sourceName": source_name,
        "sourceDevice": 1,
        "timestamp": timestamp,
        "serverReceivedTimestamp": timestamp + 50,
        "serverDeliveredTimestamp": timestamp + 60,
        "isUnidentifiedSender": True,
    }
    env.update(content)
    return env


def data_message(
    message: str | None = None,
    *,
    timestamp: int = 1_700_000_100_000,
    group_id: str | None = GROUP_ID,
    **extra: Any,
) -> dict[str, Any]:
    """Build a dataMessage like signal-cli's JsonDataMessage."""
    dm: dict[str, Any] = {
        "timestamp": timestamp,
        "message": message,
        "expiresInSeconds": 0,
        "viewOnce": False,
    }
    if group_id is not None:
        dm["groupInfo"] = {
            "groupId": group_id,
            "groupName": "Test group",
            "revision": 3,
            "type": "DELIVER",
        }
    dm.update(extra)
    return dm
