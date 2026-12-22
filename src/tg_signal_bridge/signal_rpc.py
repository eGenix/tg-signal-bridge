"""Async JSON-RPC client for the signal-cli daemon.

signal-cli (`signal-cli daemon --tcp HOST:PORT`) speaks JSON-RPC 2.0 with
one JSON object per line. The daemon runs in multi-account mode, so calls
for a specific account carry an `account` param; this client adds it
automatically, except for methods which work across accounts.

Features:

- request ID correlation for concurrent calls, with per-call timeouts
- server notifications (e.g. `receive`) are handed to a handler, one after
  the other in arrival order, from a separate task, so that the handler can
  itself make calls
- automatic reconnect with exponential backoff; an active receive
  subscription is renewed after each reconnect
- error mapping: connection problems, timeouts, IO and rate limit errors
  raise `TransientError`, all other RPC errors `SignalRpcError`
  (a `PermanentError`)
- robustness: the data comes from a remote process, so a broken line or a
  failing notification handler never stops the client; a full notification
  queue blocks the reader (backpressure) instead of dropping messages
- privacy: phone numbers are masked and remote text is truncated in log
  messages and error texts
"""

import asyncio
import itertools
import json
import logging
import re
import time
from collections.abc import Awaitable, Callable
from typing import Any

from .logs import cli_command, safe_event_id
from .model import PermanentError, TransientError

log = logging.getLogger(__name__)

type NotificationHandler = Callable[[str, Any], Awaitable[None]]

### Constants

# signal-cli specific JSON-RPC error codes
USER_ERROR = -1
IO_ERROR = -3
UNTRUSTED_KEY_ERROR = -4
RATELIMIT_ERROR = -5
CAPTCHA_REJECTED_ERROR = -6

# Error codes worth retrying
TRANSIENT_ERROR_CODES = frozenset({IO_ERROR, RATELIMIT_ERROR})

# Methods which do not take the default account param
GLOBAL_METHODS = frozenset(
    {
        "version",
        "listAccounts",
        "subscribeReceive",
        "unsubscribeReceive",
        "register",
        "verify",
        "startLink",
        "finishLink",
    }
)

# Largest accepted line from the daemon; getAttachment returns the whole
# file base64 encoded in a single line
DEFAULT_MAX_LINE_SIZE = 64 * 1024 * 1024

# Default bound of the notification queue
DEFAULT_MAX_QUEUED = 1000

# A connection must stay up this long before the reconnect backoff resets
STABLE_CONNECTION_TIME = 60.0

# Longest remote text put into log messages and error texts
MAX_LOG_TEXT = 80

# Send result types
RATE_LIMIT_FAILURE = "RATE_LIMIT_FAILURE"
NETWORK_FAILURE = "NETWORK_FAILURE"
PROOF_REQUIRED_FAILURE = "PROOF_REQUIRED_FAILURE"
# Minimum wait before retrying after a proof required (captcha) failure
PROOF_REQUIRED_RETRY = 300.0


def safe_text(value: Any) -> str:
    """Return `value` as text for logs: phone numbers masked, truncated."""
    return safe_event_id(str(value))[:MAX_LOG_TEXT]


### Errors


class SignalRpcError(PermanentError):
    """A JSON-RPC error response from signal-cli which is not worth retrying."""

    def __init__(self, code: int, message: str, data: Any = None) -> None:
        super().__init__(f"signal-cli error {code}: {safe_text(message)}")
        self.code = code
        self.data = data
        # Untruncated message, for matching specific errors; not for logs,
        # since it is not masked
        self.rpc_message = message


class SignalRpcTransientError(TransientError):
    """A JSON-RPC error response from signal-cli worth retrying.

    Used for IO errors and rate limiting.
    """

    def __init__(
        self,
        code: int,
        message: str,
        data: Any = None,
        retry_after: float | None = None,
    ) -> None:
        super().__init__(f"signal-cli error {code}: {safe_text(message)}", retry_after)
        self.code = code
        self.data = data


class SignalRpcTimeout(TransientError):
    """A call got no answer in time; the call may still have succeeded."""


def _number(value: Any) -> float | None:
    """Return `value` as float if it is a (non bool) number."""
    if isinstance(value, int | float) and not isinstance(value, bool):
        return float(value)
    return None


_CHALLENGE_TOKEN_RE = re.compile(r"[A-Za-z0-9_-]{1,128}")


def _challenge_token(entries: list[dict]) -> str | None:
    """Return the first well-formed proof challenge token in `entries`."""
    for entry in entries:
        token = entry.get("token")  # optional field
        if isinstance(token, str) and _CHALLENGE_TOKEN_RE.fullmatch(token):
            return token
    return None


def _is_proof_marker(entry: dict) -> bool:
    """True if a result or error data object marks a proof required failure."""
    return bool(entry.get("token")) or entry.get("type") == PROOF_REQUIRED_FAILURE


def classify_send_results(
    method: str, results: Any, proof: bool = False, token: str | None = None
) -> TransientError | None:
    """Return a `TransientError` if failed send results are worth retrying.

    Retrying makes sense if any recipient failed because of rate limiting,
    a network failure or a proof required challenge (a `token` or a
    PROOF_REQUIRED_FAILURE type; also when `proof` is passed in). Proof
    required failures wait at least `PROOF_REQUIRED_RETRY` seconds and log
    a hint including the challenge token (taken from the results or passed
    in as `token`), which `tgsb signal challenge` needs. Returns None
    otherwise.
    """
    entries = (
        [r for r in results if isinstance(r, dict)] if isinstance(results, list) else []
    )
    types = {r.get("type") for r in entries}  # optional fields per result
    proof = proof or any(_is_proof_marker(r) for r in entries)
    if not (proof or types & {RATE_LIMIT_FAILURE, NETWORK_FAILURE}):
        return None
    waits = [w for r in entries if (w := _number(r.get("retryAfterSeconds")))]
    retry_after = max(waits) if waits else None
    if proof:
        token = token or _challenge_token(entries)
        log.warning(
            "Signal requires a proof (captcha) challenge for %s; solve it with: %s %s",
            method,
            cli_command("signal challenge"),
            token or "<TOKEN>",
        )
        retry_after = max(retry_after or 0.0, PROOF_REQUIRED_RETRY)
    names = sorted(str(t) for t in types) or ["proof required"]
    return TransientError(f"{method} failed: {names}", retry_after=retry_after)


def _error_results(data: Any) -> Any:
    """Return the send results from an error's data, if any."""
    if not isinstance(data, dict):
        return None
    response = data.get("response")  # optional in signal-cli error data
    if not isinstance(response, dict):
        return None
    return response.get("results")  # optional, only for send results


def rpc_error(error: Any) -> SignalRpcError | SignalRpcTransientError:
    """Convert a JSON-RPC error object into an exception."""
    if not isinstance(error, dict) or not isinstance(error.get("code"), int):
        return SignalRpcError(0, f"malformed error response: {safe_text(error)}")
    code = error["code"]
    message = str(error.get("message") or "")  # message is optional in practice
    data = error.get("data")  # optional per JSON-RPC
    results = _error_results(data)
    # proof required markers make any error code transient
    proof = (isinstance(data, dict) and _is_proof_marker(data)) or _has_proof(results)
    if proof or code in TRANSIENT_ERROR_CODES:
        token = _challenge_token([data]) if isinstance(data, dict) else None
        classified = classify_send_results("call", results, proof, token)
        retry_after = classified.retry_after if classified else None
        return SignalRpcTransientError(code, message, data, retry_after)
    return SignalRpcError(code, message, data)


def _has_proof(results: Any) -> bool:
    """True if send results contain a proof required marker."""
    return isinstance(results, list) and any(
        isinstance(r, dict) and _is_proof_marker(r) for r in results
    )


def next_reconnect_delay(
    delay: float, *, uptime: float, initial: float, maximum: float
) -> float:
    """Return the delay before the next reconnect attempt.

    The backoff only resets after a connection stayed up for
    `STABLE_CONNECTION_TIME` seconds, so a flapping daemon is not hammered.
    """
    if uptime >= STABLE_CONNECTION_TIME:
        return initial
    return min(delay * 2, maximum)


### Rate limiting


class RateLimiter:
    """Simple async rate limiter enforcing a minimum interval between uses.

    Use as `async with limiter: ...`. Waiters are served in FIFO order.
    """

    # Minimum time between two acquisitions, in seconds
    interval: float = 0.0
    # Monotonic time of the last acquisition
    _last: float = 0.0
    # Lock serializing waiters (set in the constructor)
    _lock: asyncio.Lock | None = None

    def __init__(self, interval: float) -> None:
        """Create a limiter.

        Args:
            interval: minimum number of seconds between two uses
        """
        if interval < 0:
            raise ValueError(f"interval must not be negative: {interval}")
        self.interval = interval
        self._last = -interval
        self._lock = asyncio.Lock()

    async def __aenter__(self) -> None:
        """Wait until the next use is allowed."""
        async with self._lock:
            wait = self._last + self.interval - time.monotonic()
            if wait > 0:
                await asyncio.sleep(wait)
            self._last = time.monotonic()

    async def __aexit__(self, *exc_info: object) -> None:
        """Nothing to release."""


### Client


class SignalRpcClient:
    """JSON-RPC client for a signal-cli daemon listening on TCP."""

    # Daemon host and port
    host: str = "signal-cli"
    port: int = 7583
    # Account added to per-account calls; None for single account daemons
    account: str | None = None
    # Seconds to wait for a response
    timeout: float = 60.0
    # Initial and maximum delay between reconnect attempts, in seconds
    reconnect_delay: float = 1.0
    max_reconnect_delay: float = 60.0
    # Largest accepted response line, in bytes
    max_line_size: int = DEFAULT_MAX_LINE_SIZE
    # Consecutive notification handler failures (reset on success)
    handler_failures: int = 0
    subscription_id: int | None = None

    _reader: asyncio.StreamReader | None = None
    _writer: asyncio.StreamWriter | None = None
    # Request ID -> future of the response (dict, set in the constructor)
    _pending: dict[int, asyncio.Future] | None = None
    _ids: itertools.count | None = None
    _handler: NotificationHandler | None = None
    # Bounded queue of (method, params) notifications (set in constructor)
    _notifications: asyncio.Queue | None = None
    _supervisor: asyncio.Task | None = None
    _dispatcher: asyncio.Task | None = None
    _resub_task: asyncio.Task | None = None
    # Set while connected (set in the constructor)
    _connected: asyncio.Event | None = None
    _closing: bool = False
    # True while subscribing is wanted; renewed after every reconnect
    _subscribed: bool = False

    def __init__(
        self,
        host: str,
        port: int,
        *,
        account: str | None = None,
        timeout: float | None = None,
        reconnect_delay: float | None = None,
        max_reconnect_delay: float | None = None,
        max_line_size: int | None = None,
        max_queued: int = DEFAULT_MAX_QUEUED,
    ) -> None:
        """Create a client; call `connect()` before use.

        Args:
            host: daemon host name
            port: daemon TCP port
            account: account number added to per-account calls
            timeout: seconds to wait for each response
            reconnect_delay: initial delay between reconnect attempts
            max_reconnect_delay: maximum delay between reconnect attempts
            max_line_size: largest accepted response line in bytes
            max_queued: bound of the notification queue
        """
        self.host = host
        self.port = port
        if account is not None:
            self.account = account
        if timeout is not None:
            self.timeout = timeout
        if reconnect_delay is not None:
            self.reconnect_delay = reconnect_delay
        if max_reconnect_delay is not None:
            self.max_reconnect_delay = max_reconnect_delay
        if max_line_size is not None:
            self.max_line_size = max_line_size
        self._pending = {}
        self._ids = itertools.count(1)
        self._notifications = asyncio.Queue(maxsize=max_queued)
        self._connected = asyncio.Event()

    ### Connection management

    @property
    def connected(self) -> bool:
        """True while a connection to the daemon is open."""
        return self._connected.is_set()

    @property
    def subscribed(self) -> bool:
        """True while a receive subscription is active."""
        return self._subscribed and self.subscription_id is not None

    async def wait_connected(self) -> None:
        """Wait until the client is connected."""
        await self._connected.wait()

    async def connect(self, *, wait: bool = True, subscribe: bool = False) -> None:
        """Connect to the daemon and keep the connection up.

        Args:
            wait: if True, make one connection attempt and raise
                `TransientError` if it fails; if False, return at once and
                keep trying in the background with backoff
            subscribe: if True, subscribe to incoming messages after every
                (re)connect, see `subscribe()`
        """
        if self._supervisor is not None:
            return
        self._closing = False
        if subscribe:
            self._subscribed = True
        reader_task = None
        if wait:
            reader_task = await self._open()
        self._start_supervisor(reader_task)
        if self._dispatcher is None:
            self._start_dispatcher()

    def _start_supervisor(self, reader_task: asyncio.Task | None = None) -> None:
        """Start the connection supervisor task."""
        self._supervisor = asyncio.create_task(
            self._supervise(reader_task), name="signal-rpc-supervisor"
        )
        self._supervisor.add_done_callback(self._task_done)

    def _start_dispatcher(self) -> None:
        """Start the notification dispatcher task."""
        self._dispatcher = asyncio.create_task(
            self._dispatch_notifications(), name="signal-rpc-dispatcher"
        )
        self._dispatcher.add_done_callback(self._task_done)

    def _task_done(self, task: asyncio.Task) -> None:
        """Log background tasks which died and restart them."""
        if task.cancelled() or self._closing:
            return
        error = task.exception()
        log.error(
            "signal-cli client task %s died; restarting",
            task.get_name(),
            exc_info=error,
        )
        if task is self._supervisor:
            self._drop_connection("connection supervisor died")
            self._start_supervisor()
        elif task is self._dispatcher:
            self._start_dispatcher()

    async def close(self) -> None:
        """Close the connection and stop all background tasks.

        Completes even if a background task died with an error.
        """
        self._closing = True
        tasks = [t for t in (self._supervisor, self._dispatcher, self._resub_task) if t]
        for task in tasks:
            task.cancel()
        results = await asyncio.gather(*tasks, return_exceptions=True)
        for task, result in zip(tasks, results, strict=True):
            if isinstance(result, Exception):
                log.error(
                    "signal-cli client task %s had failed: %s",
                    task.get_name(),
                    safe_text(result),
                )
        self._supervisor = self._dispatcher = self._resub_task = None
        self._drop_connection("client closed")

    async def _open(self) -> asyncio.Task:
        """Open the TCP connection and start the reader task."""
        try:
            reader, writer = await asyncio.wait_for(
                asyncio.open_connection(self.host, self.port, limit=self.max_line_size),
                self.timeout,
            )
        except (OSError, TimeoutError) as e:
            raise TransientError(
                f"cannot connect to signal-cli at {self.host}:{self.port}: {e}"
            ) from e
        self._reader, self._writer = reader, writer
        self._connected.set()
        log.info("connected to signal-cli at %s:%s", self.host, self.port)
        reader_task = asyncio.create_task(
            self._read_loop(reader), name="signal-rpc-reader"
        )
        if self._subscribed:
            self._resub_task = asyncio.create_task(
                self._resubscribe(writer), name="signal-rpc-resub"
            )
        return reader_task

    async def _supervise(self, reader_task: asyncio.Task | None) -> None:
        """Keep the connection up, reconnecting with exponential backoff."""
        delay = self.reconnect_delay
        while not self._closing:
            if reader_task is None:
                try:
                    reader_task = await self._open()
                except TransientError as e:
                    log.warning("%s; retrying in %.1f s", e, delay)
                    await asyncio.sleep(delay)
                    delay = min(delay * 2, self.max_reconnect_delay)
                    continue
            connected_at = time.monotonic()
            try:
                await asyncio.wait([reader_task])
            finally:
                if not reader_task.done():
                    reader_task.cancel()
            if not reader_task.cancelled() and reader_task.exception() is not None:
                log.error(
                    "reading from signal-cli failed unexpectedly",
                    exc_info=reader_task.exception(),
                )
            reader_task = None
            self._drop_connection("connection to signal-cli lost")
            delay = next_reconnect_delay(
                delay,
                uptime=time.monotonic() - connected_at,
                initial=self.reconnect_delay,
                maximum=self.max_reconnect_delay,
            )
            if not self._closing:
                log.warning("connection to signal-cli lost; reconnecting")
                await asyncio.sleep(delay)

    def _drop_connection(self, reason: str) -> None:
        """Close the socket and fail all pending calls."""
        self._connected.clear()
        self.subscription_id = None
        if self._writer is not None:
            self._writer.close()
        self._reader = self._writer = None
        pending, self._pending = self._pending, {}
        for future in pending.values():
            if not future.done():
                future.set_exception(TransientError(reason))
                # mark as retrieved: callers may have given up already
                future.exception()

    async def _resubscribe(self, writer: asyncio.StreamWriter) -> None:
        """Subscribe to incoming messages on a new connection.

        Error responses are retried with backoff while the connection is
        up; transient failures drop the connection, so that the reconnect
        retries the subscription.
        """
        delay = self.reconnect_delay
        while self._subscribed and self._writer is writer:
            try:
                result = await self.call("subscribeReceive")
            except SignalRpcError as e:
                log.error(
                    "subscribing to Signal messages failed: %s; retrying in %.1f s",
                    e,
                    delay,
                )
                await asyncio.sleep(delay)
                delay = min(delay * 2, self.max_reconnect_delay)
                continue
            except TransientError as e:
                log.warning("subscribing to Signal messages failed: %s", e)
                if self._writer is writer:
                    writer.close()
                return
            if not isinstance(result, int) or isinstance(result, bool):
                log.error("invalid subscription id %s", safe_text(result))
                writer.close()
                return
            self.subscription_id = result
            log.info("subscribed to Signal messages (id %s)", result)
            return

    ### Reading

    async def _read_loop(self, reader: asyncio.StreamReader) -> None:
        """Read lines from the daemon until the connection closes.

        A full notification queue blocks reading (backpressure).
        """
        while True:
            try:
                line = await reader.readline()
            except (ConnectionError, asyncio.LimitOverrunError, ValueError) as e:
                # ValueError: line longer than the stream limit
                log.error("reading from signal-cli failed: %s", safe_text(e))
                return
            if not line:
                return
            notification = self._handle_line(line)
            if notification is not None:
                await self._notifications.put(notification)

    def _handle_line(self, line: bytes) -> tuple[str, Any] | None:
        """Parse one line; resolve responses, return notifications."""
        try:
            message = json.loads(line)
        except (ValueError, RecursionError) as e:
            # ValueError covers JSON and Unicode decode errors
            log.warning(
                "skipping invalid JSON from signal-cli (%d bytes): %s",
                len(line),
                type(e).__name__,
            )
            return None
        if not isinstance(message, dict):
            log.warning("skipping non-object JSON-RPC message from signal-cli")
            return None
        if "method" in message and "id" not in message:
            method = message["method"]
            if not isinstance(method, str):
                log.warning("skipping notification without valid method")
                return None
            # params are optional in JSON-RPC notifications
            return method, message.get("params")
        req_id = message.get("id")  # null for some error responses
        future = self._pending.pop(req_id, None) if isinstance(req_id, int) else None
        if future is None:
            if "error" in message:
                log.error(
                    "signal-cli error without request: %s",
                    safe_text(rpc_error(message["error"])),
                )
            else:
                log.warning("response for unknown request id %s", safe_text(req_id))
            return None
        if future.done():
            return None
        if "error" in message:
            future.set_exception(rpc_error(message["error"]))
        elif "result" in message:
            future.set_result(message["result"])
        else:
            future.set_exception(SignalRpcError(0, "response without result"))
        return None

    async def _dispatch_notifications(self) -> None:
        """Hand notifications to the handler, one at a time, in order."""
        while True:
            method, params = await self._notifications.get()
            try:
                if self._handler is None:
                    log.debug("dropping notification %s: no handler", method)
                    continue
                await self._handler(method, params)
                self.handler_failures = 0
            except Exception:
                # The single justified catch-all of this module: the input
                # comes from a remote process, and no notification may stop
                # the delivery of the following ones.
                self.handler_failures += 1
                log.exception(
                    "handling signal-cli notification %s failed (%d in a row)",
                    safe_text(method),
                    self.handler_failures,
                )
            finally:
                self._notifications.task_done()

    async def drain_notifications(self, timeout: float | None = None) -> None:
        """Wait until all notifications received so far were handled.

        Raises `TransientError` after `timeout` seconds (default: the call
        timeout). Must not be called from within the notification handler.
        """
        if self._dispatcher is None:
            return
        try:
            async with asyncio.timeout(self.timeout if timeout is None else timeout):
                await self._notifications.join()
        except TimeoutError:
            raise TransientError("timed out handling queued notifications") from None

    ### Calls

    def set_notification_handler(self, handler: NotificationHandler | None) -> None:
        """Set the coroutine function receiving `(method, params)` notifications."""
        self._handler = handler

    async def subscribe(self) -> int:
        """Subscribe to incoming messages (`--receive-mode manual`).

        The subscription is renewed automatically after reconnects. Returns
        the subscription ID.
        """
        self._subscribed = True
        result = await self.call("subscribeReceive")
        if not isinstance(result, int) or isinstance(result, bool):
            raise SignalRpcError(0, f"invalid subscription id {safe_text(result)}")
        self.subscription_id = result
        return result

    async def unsubscribe(self) -> None:
        """End the receive subscription; no renewal after reconnects.

        signal-cli stops its receive thread when the last subscription is
        gone, so new messages stay queued on the Signal server. An envelope
        being processed at that moment arrives as notification before the
        answer.

        Raises `TransientError` / `SignalRpcError` like `call()`.
        """
        self._subscribed = False
        if self._resub_task is not None and not self._resub_task.done():
            self._resub_task.cancel()
        sub_id, self.subscription_id = self.subscription_id, None
        if sub_id is None or not self.connected:
            # without connection, signal-cli has dropped the subscription
            return
        await self.call("unsubscribeReceive", subscription=sub_id)

    async def call(
        self, method: str, /, *, rpc_timeout: float | None = None, **params: Any
    ) -> Any:
        """Call `method` and return its result.

        `None` params are omitted. The default account is added for
        per-account methods unless `account` is given explicitly.
        `rpc_timeout` overrides the default timeout for this call.

        Raises:
            SignalRpcTimeout: no answer in time (the call may have worked)
            TransientError: not connected, connection lost, or a signal-cli
                IO / rate limit error
            SignalRpcError: any other error response
        """
        params = {k: v for k, v in params.items() if v is not None}
        if (
            "account" not in params
            and self.account is not None
            and method not in GLOBAL_METHODS
        ):
            params["account"] = self.account
        writer = self._writer
        if writer is None or not self.connected:
            raise TransientError(f"not connected to signal-cli (calling {method})")
        timeout = self.timeout if rpc_timeout is None else rpc_timeout
        req_id = next(self._ids)
        request: dict[str, Any] = {"jsonrpc": "2.0", "id": req_id, "method": method}
        if params:
            request["params"] = params
        future = asyncio.get_running_loop().create_future()
        self._pending[req_id] = future
        sent = False
        try:
            async with asyncio.timeout(timeout):
                writer.write(json.dumps(request).encode() + b"\n")
                await writer.drain()
                sent = True
                return await future
        except TimeoutError:
            if not sent:
                # the daemon stopped reading: give up on this connection,
                # the supervisor reconnects
                log.error("signal-cli stopped reading requests; reconnecting")
                writer.transport.abort()
                if self._writer is writer:
                    self._drop_connection("signal-cli stopped reading requests")
            raise SignalRpcTimeout(
                f"signal-cli call {method} timed out after {timeout} s"
            ) from None
        except ConnectionError as e:
            raise TransientError(f"signal-cli connection error: {e}") from e
        finally:
            self._pending.pop(req_id, None)
