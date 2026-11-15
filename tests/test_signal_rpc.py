"""Tests for the signal-cli JSON-RPC client."""

import asyncio
import logging
import time

import pytest
from fakes.fake_signal_cli import (
    ACCOUNT,
    INVALID_PARAMS,
    IO_ERROR,
    RATELIMIT_ERROR,
    USER_ERROR,
    FakeSignalCli,
    data_message,
    envelope,
)

from tg_signal_bridge.model import PermanentError, TransientError
from tg_signal_bridge.signal_rpc import (
    RateLimiter,
    SignalRpcClient,
    SignalRpcError,
    SignalRpcTimeout,
    SignalRpcTransientError,
    next_reconnect_delay,
)


@pytest.fixture
async def server():
    """Run a fake signal-cli daemon."""
    fake = FakeSignalCli()
    await fake.start()
    yield fake
    await fake.stop()


@pytest.fixture
async def client(server):
    """Connected client for the fake daemon."""
    rpc = SignalRpcClient(
        server.host,
        server.port,
        account=ACCOUNT,
        timeout=2.0,
        reconnect_delay=0.05,
        max_reconnect_delay=0.2,
    )
    await rpc.connect()
    yield rpc
    await rpc.close()


async def test_call_returns_result(client, server):
    """Results are correlated with requests."""
    assert await client.call("version") == {"version": "0.13.99"}
    result = await client.call("send", groupId="g", message="hi")
    assert result["timestamp"] > 0


async def test_account_param_added(client, server):
    """Per-account methods get the account param, global ones do not."""
    await client.call("send", groupId="g", message="hi")
    await client.call("version")
    await client.call("listAccounts")
    send, version, accounts = (
        server.requests[-3]["params"],
        server.requests[-2].get("params", {}),
        server.requests[-1].get("params", {}),
    )
    assert send["account"] == ACCOUNT
    assert "account" not in version
    assert "account" not in accounts


async def test_explicit_account_and_none_params(client, server):
    """Explicit account wins; None params are dropped."""
    await client.call("register", account="+49123", captcha=None, voice=False)
    params = server.calls("register")[-1]
    assert params == {"account": "+49123", "voice": False}


async def test_request_ids_unique(client, server):
    """Concurrent calls get unique IDs and their own results."""
    server.delays["version"] = 0.1
    results = await asyncio.gather(
        client.call("version"), client.call("listAccounts"), client.call("version")
    )
    assert results[1] == [{"number": ACCOUNT, "aci": server.accounts[ACCOUNT]}]
    ids = [r["id"] for r in server.requests]
    assert len(ids) == len(set(ids))


async def test_rpc_error_permanent(client, server):
    """User errors map to SignalRpcError (PermanentError) with code."""
    server.fail_next("send", USER_ERROR, "Group not found")
    with pytest.raises(SignalRpcError) as info:
        await client.call("send", groupId="g", message="x")
    assert isinstance(info.value, PermanentError)
    assert info.value.code == USER_ERROR
    assert "Group not found" in str(info.value)


async def test_invalid_params_permanent(server):
    """A missing account in multi account mode is a permanent error."""
    server.accounts["+49999"] = "uuid"
    rpc = SignalRpcClient(server.host, server.port, account=None, timeout=2.0)
    await rpc.connect()
    try:
        with pytest.raises(SignalRpcError) as info:
            await rpc.call("send", groupId="g", message="x")
        assert info.value.code == INVALID_PARAMS
    finally:
        await rpc.close()


async def test_rate_limit_error_transient(client, server):
    """Rate limit errors are transient and carry retry_after."""
    server.fail_next(
        "send",
        RATELIMIT_ERROR,
        "Rate limited",
        {
            "response": {
                "results": [{"type": "RATE_LIMIT_FAILURE", "retryAfterSeconds": 7}]
            }
        },
    )
    with pytest.raises(SignalRpcTransientError) as info:
        await client.call("send", groupId="g", message="x")
    assert isinstance(info.value, TransientError)
    assert info.value.retry_after == 7
    assert info.value.code == RATELIMIT_ERROR


async def test_io_error_transient(client, server):
    """IO errors are transient."""
    server.fail_next("send", IO_ERROR, "network down")
    with pytest.raises(TransientError):
        await client.call("send", groupId="g", message="x")


async def test_timeout_transient(client, server):
    """Calls without answer time out with TransientError."""
    server.silent.add("send")
    client.timeout = 0.2
    with pytest.raises(TransientError, match="timed out"):
        await client.call("send", groupId="g", message="x")


async def test_not_connected_transient():
    """Calls on an unconnected client fail transiently."""
    rpc = SignalRpcClient("127.0.0.1", 1, account=ACCOUNT)
    with pytest.raises(TransientError):
        await rpc.call("version")


async def test_connect_failure_transient(server):
    """A failed initial connect raises TransientError."""
    port = server.port
    await server.stop()
    rpc = SignalRpcClient("127.0.0.1", port, account=ACCOUNT)
    with pytest.raises(TransientError):
        await rpc.connect()
    await rpc.close()


async def test_notifications_dispatched_in_order(client, server):
    """Notifications reach the handler in order, after subscribing."""
    received = []
    done = asyncio.Event()

    async def handler(method, params):
        """Collect notifications; call back into the client."""
        # calling the client from the handler must not deadlock
        await client.call("version")
        received.append((method, params))
        if len(received) == 3:
            done.set()

    client.set_notification_handler(handler)
    sub_id = await client.subscribe()
    assert isinstance(sub_id, int)
    for ts in (1, 2, 3):
        await server.push_envelope(
            envelope(timestamp=ts, dataMessage=data_message("x"))
        )
    await asyncio.wait_for(done.wait(), 2)
    assert [p["result"]["envelope"]["timestamp"] for _, p in received] == [1, 2, 3]
    assert all(m == "receive" for m, _ in received)


async def test_reconnect_and_resubscribe(client, server):
    """After a connection loss the client reconnects and resubscribes."""
    received = asyncio.Queue()

    async def handler(method, params):
        """Queue notifications."""
        await received.put(params)

    client.set_notification_handler(handler)
    await client.subscribe()
    await server.drop_connections()
    await asyncio.wait_for(server.subscribed.wait(), 2)
    assert server.connections == 2
    await server.push_envelope(envelope(dataMessage=data_message("after")))
    params = await asyncio.wait_for(received.get(), 2)
    assert params["result"]["envelope"]["dataMessage"]["message"] == "after"
    assert await client.call("version")


async def test_pending_calls_fail_on_disconnect(client, server):
    """Pending calls fail transiently when the connection drops."""
    server.silent.add("send")
    task = asyncio.create_task(client.call("send", groupId="g", message="x"))
    await asyncio.sleep(0.05)
    await server.drop_connections()
    with pytest.raises(TransientError):
        await task


async def test_connect_retry_in_background(server):
    """connect(wait=False) keeps retrying until the daemon is up."""
    port = server.port
    await server.stop()
    rpc = SignalRpcClient(
        "127.0.0.1",
        port,
        account=ACCOUNT,
        reconnect_delay=0.05,
        max_reconnect_delay=0.1,
    )
    await rpc.connect(wait=False)
    assert not rpc.connected
    server.port = port
    await server.start()
    await asyncio.wait_for(rpc.wait_connected(), 2)
    assert await rpc.call("version")
    await rpc.close()


async def test_invalid_json_line_ignored(client, server):
    """Garbage from the server is logged and skipped."""
    await server.push_raw(b"this is not json\n")
    await server.push_raw(b"[1, 2]\n")
    assert await client.call("version") == {"version": "0.13.99"}


async def test_close_is_idempotent(client):
    """close() can be called several times."""
    await client.close()
    await client.close()
    assert not client.connected


async def test_rate_limiter_spaces_calls():
    """The rate limiter enforces a minimum interval."""
    limiter = RateLimiter(0.05)
    start = time.monotonic()
    for _ in range(4):
        async with limiter:
            pass
    assert time.monotonic() - start >= 0.15


async def test_rate_limiter_validates():
    """Negative intervals are rejected."""
    with pytest.raises(ValueError):
        RateLimiter(-1)


async def test_unsubscribe(client, server):
    """unsubscribe() ends the subscription and stops renewing it."""
    await client.subscribe()
    assert server.subscription_count() == 1
    await client.unsubscribe()
    assert server.subscription_count() == 0
    assert server.calls("unsubscribeReceive")[-1] == {"subscription": 0}
    assert client.subscription_id is None
    # no renewal after a reconnect
    await server.drop_connections()
    async with asyncio.timeout(2):
        while server.connections < 2 or not client.connected:
            await asyncio.sleep(0.01)
    await client.call("version")
    assert server.subscription_count() == 0
    # a second call is a no-op
    await client.unsubscribe()
    assert len(server.calls("unsubscribeReceive")) == 1


async def test_unsubscribe_while_disconnected(server):
    """unsubscribe() without connection only clears the state."""
    rpc = SignalRpcClient(server.host, server.port, account=ACCOUNT)
    await rpc.unsubscribe()
    assert server.calls("unsubscribeReceive") == []


async def test_drain_notifications(client, server):
    """drain_notifications() waits for queued notifications to be handled."""
    handled = []

    async def handler(method, params):
        """Handle slowly."""
        await asyncio.sleep(0.05)
        handled.append(params)

    client.set_notification_handler(handler)
    await client.subscribe()
    for ts in (1, 2):
        await server.push_envelope(envelope(timestamp=ts))
    await client.call("version")  # both notifications are queued now
    await client.drain_notifications()
    assert len(handled) == 2


### Robustness (review fixes)


async def test_handler_exceptions_do_not_kill_dispatcher(client, server, caplog):
    """Handler crashes are logged with traceback and counted."""
    calls = []

    async def handler(method, params):
        """Fail for odd timestamps."""
        ts = params["result"]["envelope"]["timestamp"]
        calls.append(ts)
        if ts % 2:
            raise RuntimeError(f"boom {ts}")

    client.set_notification_handler(handler)
    await client.subscribe()
    for ts in (1, 3, 5):
        await server.push_envelope(envelope(timestamp=ts))
    await client.call("version")
    await client.drain_notifications()
    assert calls == [1, 3, 5]
    assert client.handler_failures == 3
    assert "Traceback" in caplog.text
    await server.push_envelope(envelope(timestamp=2))
    await client.call("version")
    await client.drain_notifications()
    assert client.handler_failures == 0


class _FailingOnceQueue(asyncio.Queue):
    """Queue whose first get() raises, to simulate a crashing dispatcher."""

    failed = False

    async def get(self):
        """Raise once, then behave normally."""
        if not self.failed:
            self.failed = True
            raise RuntimeError("dispatcher crash")
        return await super().get()


async def test_dead_dispatcher_restarted(server, caplog):
    """A dispatcher task dying with an exception is restarted."""
    rpc = SignalRpcClient(server.host, server.port, account=ACCOUNT, timeout=2.0)
    rpc._notifications = _FailingOnceQueue(maxsize=10)
    received = asyncio.Queue()

    async def handler(method, params):
        """Queue notifications."""
        await received.put(params)

    rpc.set_notification_handler(handler)
    await rpc.connect()
    await rpc.subscribe()
    await server.push_envelope(envelope(timestamp=7))
    params = await asyncio.wait_for(received.get(), 2)
    assert params["result"]["envelope"]["timestamp"] == 7
    assert "restarting" in caplog.text
    await rpc.close()


async def test_close_with_dead_task(client):
    """close() completes even if a background task died with an error."""

    async def die():
        """Fail at once."""
        raise RuntimeError("dead")

    task = asyncio.create_task(die())
    await asyncio.sleep(0)
    client._resub_task = task
    await client.close()
    assert not client.connected


async def test_deeply_nested_json_skipped(client, server):
    """Lines which blow the parser's recursion limit are skipped."""
    await server.push_raw(b"[" * 200_000 + b"]" * 200_000 + b"\n")
    assert await client.call("version") == {"version": "0.13.99"}
    assert client.connected


async def test_unexpected_read_error_reconnects(client, server, monkeypatch):
    """Unexpected errors in the read loop drop the connection and reconnect."""
    original = client._handle_line
    state = {"failed": False}

    def broken(line):
        """Fail once."""
        if not state["failed"]:
            state["failed"] = True
            raise RuntimeError("unexpected")
        return original(line)

    monkeypatch.setattr(client, "_handle_line", broken)
    await server.push_raw(b'{"jsonrpc": "2.0", "method": "x"}\n')
    async with asyncio.timeout(2):
        while server.connections < 2 or not client.connected:
            await asyncio.sleep(0.01)
    assert await client.call("version")


async def test_raw_lines_not_logged(client, server, caplog):
    """Invalid lines are not logged verbatim."""
    await server.push_raw(b"not json +4915100000002 secret-content\n")
    await client.call("version")
    assert "secret-content" not in caplog.text
    assert "+4915100000002" not in caplog.text


async def test_resubscribe_retried_after_error(client, server):
    """A failing resubscription is retried with backoff."""
    await client.subscribe()
    server.fail_next("subscribeReceive", USER_ERROR, "busy")
    server.fail_next("subscribeReceive", USER_ERROR, "busy")
    await server.drop_connections()
    await asyncio.wait_for(server.subscribed.wait(), 3)
    async with asyncio.timeout(2):
        while not client.subscribed:
            await asyncio.sleep(0.01)
    assert len(server.calls("subscribeReceive")) == 4


async def test_subscribed_property(client, server):
    """subscribed reflects the subscription state."""
    assert not client.subscribed
    await client.subscribe()
    assert client.subscribed
    await client.unsubscribe()
    assert not client.subscribed


def test_reconnect_delay_reset_only_after_stable_connection():
    """Backoff resets only after a connection was healthy long enough."""
    assert next_reconnect_delay(4.0, uptime=5.0, initial=1.0, maximum=60.0) == 8.0
    assert next_reconnect_delay(40.0, uptime=5.0, initial=1.0, maximum=60.0) == 60.0
    assert next_reconnect_delay(40.0, uptime=61.0, initial=1.0, maximum=60.0) == 1.0


async def test_drain_timeout(client, server):
    """drain_notifications() gives up after its timeout."""
    blocker = asyncio.Event()

    async def handler(method, params):
        """Block."""
        await blocker.wait()

    client.set_notification_handler(handler)
    await client.subscribe()
    await server.push_envelope(envelope())
    await client.call("version")
    with pytest.raises(TransientError):
        await client.drain_notifications(timeout=0.1)
    blocker.set()


async def test_notification_queue_backpressure(server):
    """A full notification queue blocks the reader instead of dropping."""
    rpc = SignalRpcClient(
        server.host, server.port, account=ACCOUNT, timeout=2.0, max_queued=2
    )
    blocker = asyncio.Event()
    handled = []

    async def handler(method, params):
        """Block until released."""
        await blocker.wait()
        handled.append(params["result"]["envelope"]["timestamp"])

    rpc.set_notification_handler(handler)
    await rpc.connect()
    await rpc.subscribe()
    for ts in range(1, 7):
        await server.push_envelope(envelope(timestamp=ts))
    await asyncio.sleep(0.1)
    assert rpc._notifications.qsize() <= 2
    blocker.set()
    async with asyncio.timeout(2):
        while len(handled) < 6:
            await asyncio.sleep(0.01)
    assert handled == [1, 2, 3, 4, 5, 6]
    await rpc.close()


async def test_call_timeout_override(client, server):
    """A per call timeout overrides the default; timeouts are typed."""
    server.delays["version"] = 0.3
    client.timeout = 0.1
    with pytest.raises(SignalRpcTimeout):
        await client.call("version")
    assert await client.call("version", rpc_timeout=2.0) == {"version": "0.13.99"}


async def test_error_payload_not_logged(client, server, caplog):
    """Error responses without request are logged truncated and masked."""
    caplog.set_level(logging.DEBUG)
    await server.push_raw(
        b'{"jsonrpc":"2.0","id":null,"error":{"code":-1,"message":"'
        + b"+4915100000002 "
        + b"x" * 300
        + b'"}}\n'
    )
    await client.call("version")
    assert "+4915100000002" not in caplog.text
    assert "x" * 100 not in caplog.text


### Re-check fixes


async def test_write_timeout_when_daemon_stops_reading():
    """A daemon which stops reading cannot block calls forever."""
    connections = []

    async def handle(reader, writer):
        """Accept, never read."""
        connections.append(writer)
        await asyncio.sleep(3600)

    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    rpc = SignalRpcClient(
        "127.0.0.1", port, account=ACCOUNT, timeout=0.3, reconnect_delay=0.05
    )
    await rpc.connect()
    other = asyncio.create_task(rpc.call("version", rpc_timeout=5))
    await asyncio.sleep(0.05)
    with pytest.raises(SignalRpcTimeout):
        await rpc.call("send", message="x" * 30_000_000)
    with pytest.raises(TransientError):
        await asyncio.wait_for(other, 1)
    async with asyncio.timeout(2):
        while len(connections) < 2:
            await asyncio.sleep(0.01)
    await asyncio.wait_for(rpc.close(), 2)
    for writer in connections:
        writer.close()
    server.close()


async def test_proof_required_any_error_code(client, server, caplog):
    """Proof required markers make any error transient with >= 300 s."""
    server.fail_next(
        "send",
        USER_ERROR,
        "Failed to send message",
        {"response": {"results": [{"type": "PROOF_REQUIRED_FAILURE"}]}},
    )
    with pytest.raises(TransientError) as info:
        await client.call("send", groupId="g", message="x")
    assert info.value.retry_after >= 300
    assert "challenge" in caplog.text
    server.fail_next("send", -32603, "x", {"token": "abc"})
    with pytest.raises(TransientError) as info:
        await client.call("send", groupId="g", message="x")
    assert info.value.retry_after >= 300


async def test_proof_required_logs_challenge_token(client, server, caplog):
    """The challenge token is logged with the command to solve it."""
    server.fail_next("send", -32603, "x", {"token": "tok-123_abc"})
    with pytest.raises(TransientError):
        await client.call("send", groupId="g", message="x")
    assert "tgsb signal challenge tok-123_abc" in caplog.text
    caplog.clear()
    results = {"response": {"results": [{"type": "X", "token": "res-tok"}]}}
    server.fail_next("send", USER_ERROR, "Failed", results)
    with pytest.raises(TransientError):
        await client.call("send", groupId="g", message="x")
    assert "tgsb signal challenge res-tok" in caplog.text


async def test_proof_required_malformed_token_not_logged(client, server, caplog):
    """Malformed tokens are never logged (no log injection)."""
    server.fail_next("send", -32603, "x", {"token": "bad\ntoken; rm"})
    with pytest.raises(TransientError):
        await client.call("send", groupId="g", message="x")
    assert "bad\ntoken" not in caplog.text
    assert "tgsb signal challenge <TOKEN>" in caplog.text
