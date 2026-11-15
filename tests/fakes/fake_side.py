"""In-memory `Side` implementation for testing the bridge core.

The fake records all calls, hands out message refs from a counter, can
inject events into the bridge sink and can be told to fail upcoming calls
with `TransientError` or `PermanentError`.
"""

import asyncio
from collections.abc import Callable
from dataclasses import dataclass

from tg_signal_bridge.model import (
    BridgeEvent,
    EventSink,
    HealthStatus,
    MessageRef,
    OutgoingMessage,
    Platform,
    TransientError,
)


@dataclass(slots=True)
class SentMessage:
    """A message sent via the fake side."""

    chat_id: str
    message: OutgoingMessage
    refs: list[MessageRef]


class FakeSide:
    """Fake platform side recording all calls."""

    # Platform this side represents
    platform: Platform = Platform.TELEGRAM
    # Chat filter set by the core; None accepts all chats
    chat_filter: Callable[[str], bool] | None = None
    # Event sink set by start(); None while stopped
    sink: EventSink | None = None
    # Whether start() was called and stop() was not
    started: bool = False
    # Number of stop() calls
    stop_calls: int = 0
    # True once stop() was called; sends fail afterwards
    stopped: bool = False
    # Whether events are still delivered (False after stop_receiving())
    receiving: bool = True
    # Events emitted to the sink from within stop_receiving(), like a side
    # passing on events still in processing (default: [], set in the
    # constructor)
    pending_on_stop: list[BridgeEvent] = None
    # Sent messages (default: empty list, set in the constructor)
    sent: list[SentMessage] = None
    # Edits as (target, message) tuples (default: [], set in the constructor)
    edits: list[tuple[MessageRef, OutgoingMessage]] = None
    # Deleted refs (default: [], set in the constructor)
    deleted: list[MessageRef] = None
    # Native reactions as (target, emoji, remove) (default: [], set in
    # the constructor)
    reactions: list[tuple[MessageRef, str, bool]] = None
    # Sender IDs passed with the native reactions (default: [], set in the
    # constructor)
    reaction_senders: list[str | None] = None
    # Emojis supported natively; None means all are supported
    native_emojis: set[str] | None = None
    # Exceptions raised by the next calls of any send/edit/delete/reaction
    # method, in order; None lets a call succeed (default: [], set in the
    # constructor)
    failures: list[Exception | None] = None
    # Acknowledged event IDs, in order (default: [], set in the constructor)
    acked: list[str] = None
    # Result of chat_available(); an exception instance gets raised
    available: bool | Exception = True
    # Chat IDs passed to chat_available() (default: [], set in the
    # constructor)
    availability_checks: list[str] = None
    # Result of health(); None reports healthy while started, an
    # exception instance gets raised
    health_result: HealthStatus | Exception | None = None
    # Number of attempted calls, including failed ones
    attempts: int = 0
    # Number of native messages created per send_message() call
    refs_per_send: int = 1
    # Optional event which blocks send_message() until set
    gate: asyncio.Event | None = None
    # Counter used to create message IDs
    _next_id: int = 1000

    def __init__(self, platform: Platform, *, native_emojis: set[str] | None = None):
        """Create a fake side.

        Args:
            platform: platform the side represents
            native_emojis: emojis supported natively, None for all
        """
        self.platform = platform
        self.native_emojis = native_emojis
        self.sent = []
        self.edits = []
        self.deleted = []
        self.reactions = []
        self.failures = []
        self.acked = []
        self.reaction_senders = []
        self.pending_on_stop = []
        self.availability_checks = []

    ### Test helpers

    def fail_next(self, *errors: Exception | None) -> None:
        """Let the next calls raise the given exceptions, one per call.

        None entries let the corresponding call succeed.
        """
        self.failures.extend(errors)

    async def inject(self, event: BridgeEvent) -> None:
        """Deliver an event to the sink, as the real side would."""
        assert self.sink is not None, "side not started"
        await self.sink(event)

    def _attempt(self) -> None:
        """Count a call attempt and raise a queued failure, if any.

        Raises `TransientError` once the side was stopped.
        """
        if self.stopped:
            raise TransientError("not connected")
        self.attempts += 1
        if self.failures:
            failure = self.failures.pop(0)
            if failure is not None:
                raise failure

    def _new_ref(self, chat_id: str) -> MessageRef:
        """Create a new message ref on this platform."""
        self._next_id += 1
        author = "+bridge" if self.platform is Platform.SIGNAL else None
        return MessageRef(self.platform, chat_id, str(self._next_id), author)

    ### Side interface

    async def start(self, sink: EventSink) -> None:
        """Remember the sink."""
        self.sink = sink
        self.started = True

    async def stop_receiving(self) -> None:
        """Stop delivering events, after passing on the pending ones."""
        while self.pending_on_stop:
            await self.inject(self.pending_on_stop.pop(0))
        self.receiving = False

    async def stop(self) -> None:
        """Stop receiving and sending."""
        self.receiving = False
        self.started = False
        self.stopped = True
        self.stop_calls += 1

    def acknowledge(self, event_id: str) -> None:
        """Record the acknowledged event ID."""
        self.acked.append(event_id)

    async def send_message(
        self, chat_id: str, message: OutgoingMessage
    ) -> list[MessageRef]:
        """Record the message and return new refs."""
        if self.gate is not None:
            await self.gate.wait()
        self._attempt()
        refs = [self._new_ref(chat_id) for _ in range(self.refs_per_send)]
        self.sent.append(SentMessage(chat_id, message, refs))
        return refs

    async def edit_message(self, target: MessageRef, message: OutgoingMessage) -> None:
        """Record the edit."""
        self._attempt()
        self.edits.append((target, message))

    async def delete_message(self, target: MessageRef) -> None:
        """Record the deletion."""
        self._attempt()
        self.deleted.append(target)

    async def send_reaction(
        self,
        target: MessageRef,
        emoji: str,
        remove: bool = False,
        *,
        sender_id: str | None = None,
    ) -> bool:
        """Record native reactions; return False for unsupported emojis."""
        self._attempt()
        if self.native_emojis is not None and emoji not in self.native_emojis:
            return False
        self.reactions.append((target, emoji, remove))
        self.reaction_senders.append(sender_id)
        return True

    async def chat_available(self, chat_id: str) -> bool:
        """Return or raise the configured availability result."""
        self.availability_checks.append(chat_id)
        if isinstance(self.available, Exception):
            raise self.available
        return self.available

    async def health(self) -> HealthStatus:
        """Return or raise the configured health result.

        Without one, the side reports healthy while started.
        """
        if isinstance(self.health_result, Exception):
            raise self.health_result
        if self.health_result is not None:
            return self.health_result
        return HealthStatus(self.platform, self.started, "fake")
