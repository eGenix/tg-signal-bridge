"""Core router forwarding events between the Telegram and the Signal side.

Both sides deliver their events to `Bridge.handle_event()`. The bridge
checks each event against the configured group pairs, de-duplicates it,
applies the per pair content type switches and puts it into an ordered
queue per (pair, direction). One worker task per queue forwards the events
one by one, which preserves the message order within a pair.

Delivery semantics:

- there is no durable outbox (no message content is ever stored); instead,
  sides keep events unconfirmed upstream until the core acknowledges them
  (`Side.acknowledge()`), so that a crash or restart leads to a
  redelivery instead of a loss
- an event is marked as processed in the store only once its processing
  is finished: forwarded, skipped or failed permanently; forwarded
  messages are marked in the same transaction as their message mapping,
  emulated reactions right after recording them
- at intake, an event already marked as processed, or currently in
  flight, is a duplicate; it is acknowledged and skipped
- delivery is at-least-once in the narrow window between a successful
  send and the commit marking the event as processed: a crash there can
  cause a duplicate after a restart, which is preferred over a loss
- temporary failures (`TransientError`) are retried with exponential
  backoff and jitter, so a side being down delays messages instead of
  dropping them; once `retry_horizon_minutes` have passed since the event
  was received, it is logged as failed and skipped (and so are the older
  queued events of the same pair)
- a `PermanentError` starting with "chat unavailable:" degrades the whole
  pair: its events are skipped (and acknowledged) until a periodic
  re-check via `Side.chat_available()` succeeds; repeated internal errors
  degrade a pair until the bridge is restarted
- on shutdown, the sides stop receiving first, then the queues get up to
  `drain_timeout` seconds to drain while the sides can still send; events
  left over are not acknowledged and get redelivered after a restart
  where the platform supports it
"""

import asyncio
import logging
import random
import sqlite3
import time
from collections import Counter
from collections.abc import Awaitable, Callable, Coroutine
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from tg_signal_bridge import emulation
from tg_signal_bridge.config import Config, ConfigFile, PairConfig, load_config
from tg_signal_bridge.logs import TRACE, redact, safe_event_id
from tg_signal_bridge.model import (
    BridgeError,
    BridgeEvent,
    ChatMigrated,
    ChatMigratedError,
    ConfigError,
    ContentType,
    DeleteMessage,
    EditMessage,
    MessageRef,
    NewMessage,
    PermanentError,
    Platform,
    Reaction,
    Sender,
    Side,
    TransientError,
)
from tg_signal_bridge.store import Store, StoreError

log = logging.getLogger(__name__)

# The Telegram Bot API refuses uploads larger than this
TELEGRAM_MAX_UPLOAD_MB = 50

# Prefix of PermanentError messages reporting a pair level problem, e.g.
# the bot was removed from the chat or the chat does not exist
CHAT_UNAVAILABLE = "chat unavailable:"

# Reason used for pairs degraded by repeated internal errors
INTERNAL_ERROR = "internal error"

# Errors expected while forwarding or doing maintenance work
EXPECTED_ERRORS = (BridgeError, StoreError, sqlite3.Error, OSError, ValueError)

_MB = 1024 * 1024

# Content type switch for the non message events
_EVENT_CONTENT_TYPES: dict[type, ContentType] = {
    EditMessage: ContentType.EDITS,
    Reaction: ContentType.REACTIONS,
    DeleteMessage: ContentType.DELETIONS,
}

type QueueKey = tuple[str, Platform]
type TaskFactory = Callable[[], Coroutine[None, None, None]]


@dataclass(slots=True)
class QueueItem:
    """An event waiting to be forwarded within a group pair."""

    pair: PairConfig
    event: BridgeEvent
    # Bridge clock time when the event was received
    received: float


@dataclass(slots=True)
class Degraded:
    """Why and since when a group pair is degraded."""

    reason: str
    since: datetime
    # Platform whose chat became unavailable
    target: Platform
    # False for problems which a re-check cannot fix (internal errors)
    recheck: bool = True


@dataclass(slots=True)
class SideHealth:
    """Result of the last health check of a side."""

    # None until the first check
    ok: bool | None = None
    detail: str = "not checked yet"
    checked_at: datetime | None = None


@dataclass(slots=True)
class PairState:
    """Runtime status of a group pair, reported by `Bridge.status()`."""

    last_error: str | None = None
    last_error_at: datetime | None = None
    # Set while the pair is degraded, None otherwise
    degraded: Degraded | None = None
    # Number of consecutive unexpected errors
    unexpected_errors: int = 0


def _discard_files(event: BridgeEvent, keep: BridgeEvent | None = None) -> None:
    """Delete the local attachment files of a message event.

    Files which are also referenced by `keep` are left in place.
    """
    if not isinstance(event, NewMessage):
        return
    keep_paths = set()
    if isinstance(keep, NewMessage):
        keep_paths = {a.path for a in keep.attachments if a.path is not None}
    for attachment in event.attachments:
        path = attachment.path
        if path is None or path in keep_paths:
            continue
        try:
            path.unlink(missing_ok=True)
        except OSError as error:
            log.warning("Could not delete attachment file %s: %s", path, error)


def _is_chat_unavailable(error: Exception) -> bool:
    """Return True for errors reporting a chat level problem."""
    return isinstance(error, PermanentError) and str(error).startswith(CHAT_UNAVAILABLE)


class Bridge:
    """Route events between the two sides for all configured group pairs."""

    # Initial backoff delay for transient errors, in seconds
    backoff_initial: float = 1.0
    # Maximum backoff delay, in seconds
    backoff_max: float = 300.0
    # Shortest wait before a retry, in seconds
    backoff_min: float = 0.5
    # Relative random jitter applied to backoff delays (0.2 = +-20%)
    jitter: float = 0.2
    # Interval between two purges of expired message map entries, in seconds
    purge_interval: float = 24 * 3600.0
    # Seconds to wait for the queues to drain on shutdown
    drain_timeout: float = 5.0
    # Monotonic clock used for the retry horizon; replaceable in tests
    clock: Callable[[], float] = staticmethod(time.monotonic)
    # Interval between re-checks of degraded pairs, in seconds
    recheck_interval: float = 600.0
    # Interval between side health checks, in seconds
    health_interval: float = 60.0
    # Interval between sweeps for expired disappearing messages, in seconds
    expiry_interval: float = 60.0
    # Failed sweeps after which deleting an expired message is given up
    max_expiry_attempts: int = 5
    # Interval between checks of the config file for removed or disabled
    # pairs, in seconds
    config_reload_interval: float = 30.0
    # Seconds to wait for the config file lock when saving a migration
    config_lock_timeout: float = 3.0
    # Consecutive unexpected errors after which a pair gets degraded
    max_unexpected_errors: int = 5
    # Delay before restarting a dead background task, doubled on each
    # restart up to `task_restart_max`, in seconds
    task_restart_initial: float = 1.0
    task_restart_max: float = 60.0
    # Seconds of running after which a background task counts as healthy
    # again, resetting its restart delay
    task_healthy_after: float = 300.0
    # Seconds during which repeated events from the same unknown chat are
    # only logged at DEBUG
    unknown_chat_log_interval: float = 3600.0

    # Bridge configuration; pairs get updated in place on chat migrations
    config: Config = None
    # Database store; opened and closed by the caller
    store: Store = None
    # The two sides, by platform (default: {}, set in the constructor)
    sides: dict[Platform, Side] = None
    # Optional config file editor, used to persist chat migrations
    config_file: ConfigFile | None = None

    # Event queues per (pair name, target platform) (default: {}, set in
    # the constructor)
    _queues: dict[QueueKey, asyncio.Queue[QueueItem]] = None
    # Worker tasks per queue key (default: {}, set in the constructor)
    _workers: dict[QueueKey, asyncio.Task] = None
    # Item each worker is currently processing (default: {}, set in the
    # constructor)
    _current: dict[QueueKey, QueueItem] = None
    # IDs of events accepted but not finished yet (default: set(), set in
    # the constructor)
    _in_flight: set[str] = None
    # IDs of events already marked as processed in the store while being
    # forwarded (default: set(), set in the constructor)
    _marked: set[str] = None
    # IDs of events whose sending to the other side has started (default:
    # set(), set in the constructor)
    _sending: set[str] = None
    # Last error per queue whose last event hit the retry horizon, until an
    # event of the queue gets forwarded again (default: {}, set in the
    # constructor)
    _horizon_hit: dict[QueueKey, str] = None
    # Refs already deleted per delete event, kept across retries (default:
    # {}, set in the constructor)
    _deleted: dict[str, set[MessageRef]] = None
    # Sides started by run(), stopped again by shutdown() (default: [], set
    # in the constructor)
    _started: list[Side] = None
    # Per pair runtime status (default: {}, set in the constructor)
    _pair_state: dict[str, PairState] = None
    # Event counters (default: Counter(), set in the constructor)
    _counters: Counter = None
    # Background tasks started by run() by name: daily purge, re-checks of
    # degraded pairs, side health checks and the expiry sweep (default:
    # {}, set in the constructor)
    _tasks: dict[str, asyncio.Task] = None
    # Last health check result per side (default: {}, set in the
    # constructor)
    _side_health: dict[Platform, SideHealth] = None
    # Clock time of the last WARNING per unknown (platform, chat) (default:
    # {}, set in the constructor)
    _unknown_chats: dict[tuple[Platform, str], float] = None
    # Chat migrations not yet saved to the config file, old -> new
    # Telegram chat ID (default: {}, set in the constructor)
    _pending_migrations: dict[int, int] = None
    # Old chat IDs of pending migrations already warned about (default:
    # set(), set in the constructor)
    _migration_warned: set[int] = None
    # Serializes saving pending migrations (default: Lock, set in the
    # constructor)
    _migration_lock: asyncio.Lock = None
    # Current restart delay per background task (default: {}, set in the
    # constructor)
    _task_restarts: dict[str, float] = None
    # Copies already deleted per pending expiry, by (pair, source),
    # skipped on retries (default: {}, set in the constructor)
    _expiry_deleted: dict[tuple[str, MessageRef], set[MessageRef]] = None
    # Last config file problem or change notice logged by reload_config(),
    # used to log each only once
    _config_notice: str | None = None
    # Set by shutdown() to let run() return (default: Event, set in the
    # constructor)
    _stop: asyncio.Event = None
    # True while run() is active
    _running: bool = False
    # True once shutdown() was called
    _shutting_down: bool = False
    # True once the sides stopped receiving; new events are refused
    _closed: bool = False

    def __init__(
        self,
        config: Config,
        store: Store,
        telegram: Side,
        signal: Side,
        *,
        config_file: ConfigFile | None = None,
        drain_timeout: float | None = None,
    ) -> None:
        """Create the bridge.

        Args:
            config: validated bridge configuration
            store: opened store; the bridge does not close it
            telegram: the Telegram side
            signal: the Signal side
            config_file: config file editor used to persist chat
                migrations; migrations only update the in-memory config
                if not given
            drain_timeout: seconds to wait for the queues to drain on
                shutdown
        """
        self.config = config
        self.store = store
        self.sides = {Platform.TELEGRAM: telegram, Platform.SIGNAL: signal}
        if config_file is not None:
            self.config_file = config_file
        if drain_timeout is not None:
            self.drain_timeout = drain_timeout
        self._queues = {}
        self._workers = {}
        self._current = {}
        self._in_flight = set()
        self._marked = set()
        self._sending = set()
        self._deleted = {}
        self._horizon_hit = {}
        self._pending_migrations = {}
        self._migration_warned = set()
        self._migration_lock = asyncio.Lock()
        self._task_restarts = {}
        self._expiry_deleted = {}
        self._started = []
        self._pair_state = {pair.name: PairState() for pair in config.pairs}
        self._counters = Counter()
        self._tasks = {}
        self._side_health = {platform: SideHealth() for platform in Platform}
        self._unknown_chats = {}
        self._stop = asyncio.Event()
        for platform, side in self.sides.items():
            side.chat_filter = self._chat_filter(platform)

    def _chat_filter(self, platform: Platform) -> Callable[[str], bool]:
        """Return a filter accepting the chats of enabled pairs.

        It reads the current in-memory config, so migrations are
        reflected.
        """

        def accept(chat_id: str) -> bool:
            """Return True if `chat_id` belongs to an enabled pair."""
            return self.config.pair_for(platform, chat_id) is not None

        return accept

    ### Lifecycle

    async def run(self) -> None:
        """Start both sides and forward events until cancelled.

        `shutdown()` is always run on exit, also when cancelled.
        """
        self._running = True
        try:
            self._purge_media_dir()
            for side in self.sides.values():
                await side.start(self.handle_event)
                self._started.append(side)
            self._start_task("purge", self._purge_loop)
            self._start_task("recheck", self._recheck_loop)
            self._start_task("health", self._health_loop)
            self._start_task("expiry", self._expiry_loop)
            if self.config_file is not None:
                self._start_task("config", self._config_loop)
            log.info("Bridge running with %d group pair(s)", len(self.config.pairs))
            await self._stop.wait()
        finally:
            await self.shutdown()

    def _start_task(self, name: str, factory: TaskFactory, delay: float = 0) -> None:
        """Start a background task which gets restarted if it dies.

        Restarts are delayed with exponential backoff, which is reset once
        the task ran for `task_healthy_after` seconds.
        """
        started = self.clock() + delay

        async def run() -> None:
            """Wait for the restart delay, then run the task."""
            if delay:
                await asyncio.sleep(delay)
            await factory()

        task = asyncio.create_task(run(), name=f"bridge-{name}")
        self._tasks[name] = task

        def restart(task: asyncio.Task) -> None:
            """Log an unexpected end of the task and restart it."""
            if task.cancelled() or self._closed:
                return
            if self.clock() - started >= self.task_healthy_after:
                self._task_restarts.pop(name, None)
            next_delay = self._task_restarts.get(name, self.task_restart_initial)
            self._task_restarts[name] = min(next_delay * 2, self.task_restart_max)
            log.error(
                "Background task %s ended unexpectedly, restarting in %.1f s",
                name,
                next_delay,
                exc_info=task.exception(),
            )
            self._start_task(name, factory, next_delay)

        task.add_done_callback(restart)

    def _purge_media_dir(self) -> None:
        """Delete media files left over from an earlier run.

        Only regular files directly in the media dir are removed.
        """
        media_dir = self.config.bridge.media_dir
        if not media_dir.is_dir():
            return
        count = 0
        for path in media_dir.iterdir():
            if path.is_symlink() or not path.is_file():
                continue
            try:
                path.unlink()
            except OSError as error:
                log.warning("Could not delete leftover media file %s: %s", path, error)
            else:
                count += 1
        log.info("Deleted %d leftover media file(s) in %s", count, media_dir)

    async def shutdown(self) -> None:
        """Stop the sides and the workers; safe to call more than once.

        The sides stop receiving first, then the queued events get up to
        `drain_timeout` seconds to be forwarded while the sides can still
        send. Events left over are not acknowledged, so that the sides can
        deliver them again after a restart.
        """
        if self._shutting_down:
            return
        self._shutting_down = True
        self._stop.set()
        try:
            # Events delivered until stop_receiving() returns are accepted
            for side in self._started:
                try:
                    await side.stop_receiving()
                except (BridgeError, OSError) as error:
                    log.error(
                        "Stopping to receive on the %s side failed: %s",
                        side.platform,
                        error,
                    )
            self._closed = True
            tasks = list(self._tasks.values())
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            self._tasks.clear()
            try:
                await asyncio.wait_for(self.wait_idle(), self.drain_timeout)
            except TimeoutError:
                log.warning(
                    "Queues not drained within %.1f seconds", self.drain_timeout
                )
            workers = list(self._workers.values())
            for task in workers:
                task.cancel()
            await asyncio.gather(*workers, return_exceptions=True)
            self._workers.clear()
            self._drop_undelivered()
            while self._started:
                side = self._started.pop()
                try:
                    await side.stop()
                except (BridgeError, OSError) as error:
                    log.error("Stopping the %s side failed: %s", side.platform, error)
        finally:
            self._running = False
        log.info("Bridge stopped")

    def _drop_undelivered(self) -> None:
        """Forget the events left over on shutdown, without acknowledging.

        An event interrupted while being sent may have reached the other
        side partially; this gets logged, since its redelivery can cause a
        (partial) duplicate.
        """
        items = list(self._current.values())
        self._current.clear()
        for queue in self._queues.values():
            while not queue.empty():
                items.append(queue.get_nowait())
                queue.task_done()
        for item in items:
            event_id = item.event.event_id
            if event_id in self._sending:
                self._counters["interrupted"] += 1
                log.warning(
                    "Event %s interrupted while being sent on shutdown, "
                    "possibly partially delivered",
                    safe_event_id(event_id),
                )
            _discard_files(item.event)
        self._in_flight.clear()
        self._sending.clear()
        if items:
            self._counters["undelivered"] += len(items)
            log.warning(
                "%d event(s) not forwarded on shutdown, left for redelivery",
                len(items),
            )

    async def wait_idle(self) -> None:
        """Wait until all queues are empty and all events are processed."""
        while True:
            queues = list(self._queues.values())
            for queue in queues:
                await queue.join()
            if len(queues) == len(self._queues) and all(
                queue.empty() for queue in self._queues.values()
            ):
                return

    def status(self) -> dict:
        """Return the runtime status for health checks and the CLI."""
        queues = {
            f"{name}:{target.other}->{target}": queue.qsize()
            + (1 if (name, target) in self._current else 0)
            for (name, target), queue in self._queues.items()
        }
        pairs = {
            name: {
                "last_error": state.last_error,
                "last_error_at": (
                    state.last_error_at.isoformat() if state.last_error_at else None
                ),
                "degraded": (
                    None
                    if state.degraded is None
                    else {
                        "reason": state.degraded.reason,
                        "since": state.degraded.since.isoformat(),
                        "direction": (
                            f"{state.degraded.target.other}->{state.degraded.target}"
                        ),
                    }
                ),
            }
            for name, state in self._pair_state.items()
        }
        sides = {
            str(platform): {
                "ok": health.ok,
                "detail": health.detail,
                "checked_at": (
                    health.checked_at.isoformat() if health.checked_at else None
                ),
            }
            for platform, health in self._side_health.items()
        }
        return {
            "running": self._running,
            "sides": sides,
            "queues": queues,
            "pairs": pairs,
            "counters": dict(self._counters),
        }

    ### Event intake

    async def handle_event(self, event: BridgeEvent) -> None:
        """Accept an event from one of the sides and queue it.

        This is the event sink passed to both sides.
        """
        self._counters["received"] += 1
        received = self.clock()
        log.log(
            TRACE,
            "Received %s %s",
            type(event).__name__,
            safe_event_id(event.event_id),
        )
        if self._closed:
            log.warning(
                "Bridge shutting down, event %s not accepted",
                safe_event_id(event.event_id),
            )
            _discard_files(event)
            return
        if event.event_id in self._in_flight:
            self._counters["duplicates"] += 1
            log.debug("Skipping in-flight event %s", safe_event_id(event.event_id))
            # Not acknowledged now: acknowledgements are per event ID, so
            # the one sent when the original finishes covers this one too.
            # Its files are left alone, they may be shared with the event in
            # flight; leftovers get purged on the next start.
            return
        self._in_flight.add(event.event_id)
        try:
            if isinstance(event, ChatMigrated):
                await self._migrate_chat(event)
                admitted = None
            else:
                admitted = await self._admit(event)
        except BaseException:
            # Not accepted (e.g. a store error, reported to the side), so a
            # redelivery must not be taken for a duplicate
            self._in_flight.discard(event.event_id)
            raise
        if admitted is None:
            await self._finish(event)
            return
        pair, queued = admitted
        # Delete the files of parts dropped by the content type switches
        _discard_files(event, keep=queued)
        self._enqueue(pair, queued, received)

    def _log_unknown_chat(self, event: BridgeEvent) -> None:
        """Log an event from an unknown or disabled chat (damped)."""
        for pair in self.config.pairs:
            if not pair.enabled and pair.chat_id(event.platform) == event.chat_id:
                log.debug(
                    "Ignoring event %s, pair %s disabled",
                    safe_event_id(event.event_id),
                    pair.name,
                )
                return
        key = (event.platform, event.chat_id)
        now = self.clock()
        last = self._unknown_chats.get(key)
        level = logging.WARNING
        if last is not None and now - last < self.unknown_chat_log_interval:
            level = logging.DEBUG
        else:
            self._unknown_chats[key] = now
        log.log(
            level,
            "Ignoring event %s from unknown %s chat %s",
            safe_event_id(event.event_id),
            event.platform,
            event.chat_id,
        )

    async def _admit(self, event: BridgeEvent) -> tuple[PairConfig, BridgeEvent] | None:
        """Check an event; None if it is not to be forwarded.

        Returns the pair and the event as filtered by the pair's content
        type switches.
        """
        pair = self.config.pair_for(event.platform, event.chat_id)
        if pair is None:
            self._counters["ignored"] += 1
            self._log_unknown_chat(event)
            return None
        if isinstance(event, NewMessage) and await self.store.is_bridge_message(
            event.source
        ):
            self._counters["ignored"] += 1
            log.debug(
                "Ignoring echo of bridge message %s", safe_event_id(event.event_id)
            )
            return None
        if await self.store.is_processed(event.event_id):
            self._counters["duplicates"] += 1
            log.debug("Skipping duplicate event %s", safe_event_id(event.event_id))
            return None
        await self.store.upsert_user(event.sender)
        if isinstance(event, Reaction) and not emulation.is_valid_reaction_emoji(
            event.emoji
        ):
            # Only single emojis are bridged; the content is not logged
            self._counters["invalid"] += 1
            log.info(
                "Skipping reaction %s: not a single emoji",
                safe_event_id(event.event_id),
            )
            return None
        filtered = self._apply_switches(pair, event)
        if filtered is None:
            self._counters["filtered"] += 1
            log.debug(
                "Event %s disabled for pair %s",
                safe_event_id(event.event_id),
                pair.name,
            )
            return None
        return pair, filtered

    async def _finish(self, event: BridgeEvent) -> None:
        """Conclude the processing of an event.

        Called exactly once per received event which needs no further
        processing (forwarded, skipped or failed permanently): marks it as
        processed in the store, deletes its attachment files and
        acknowledges it to the side it came from. Events left over on
        shutdown are not finished, so that the side can deliver them again
        after a restart.
        """
        event_id = event.event_id
        try:
            if event_id not in self._marked:
                await self.store.claim_event(event_id)
        except (StoreError, sqlite3.Error) as error:
            log.error(
                "Could not mark event %s as processed: %s",
                safe_event_id(event_id),
                error,
            )
        finally:
            self._marked.discard(event_id)
            self._in_flight.discard(event_id)
            self._sending.discard(event_id)
            self._deleted.pop(event_id, None)
            _discard_files(event)
        try:
            self.sides[event.platform].acknowledge(event_id)
        except Exception:
            # A failing acknowledgement must not stop the worker or the
            # intake; the side gets the event again after a restart
            log.exception("Acknowledging event %s failed", safe_event_id(event_id))

    def _apply_switches(
        self, pair: PairConfig, event: BridgeEvent
    ) -> BridgeEvent | None:
        """Apply the pair's content type switches; None if nothing is left."""
        enabled = pair.enabled_types()
        if isinstance(event, NewMessage):
            return emulation.filter_content(event, enabled)
        if _EVENT_CONTENT_TYPES[type(event)] in enabled:
            return event
        return None

    def _enqueue(self, pair: PairConfig, event: BridgeEvent, received: float) -> None:
        """Put an event into its pair queue, starting the worker if needed."""
        key = (pair.name, event.platform.other)
        queue = self._queues.get(key)
        if queue is None:
            queue = self._queues[key] = asyncio.Queue()
        if key not in self._workers:
            self._start_worker(key, queue)
        queue.put_nowait(QueueItem(pair, event, received))

    ### Workers

    def _start_worker(self, key: QueueKey, queue: asyncio.Queue[QueueItem]) -> None:
        """Start the worker of a queue; it gets restarted if it dies."""
        task = asyncio.create_task(
            self._worker(key, queue), name=f"bridge-{key[0]}-{key[1]}"
        )
        self._workers[key] = task

        def restart(task: asyncio.Task) -> None:
            """Log an unexpected end of the worker and restart it."""
            if task.cancelled() or self._closed:
                return
            log.error(
                "Worker for pair %s to %s died, restarting",
                key[0],
                key[1],
                exc_info=task.exception(),
            )
            item = self._current.pop(key, None)
            if item is not None:
                # The event is left unacknowledged for a redelivery
                self._in_flight.discard(item.event.event_id)
                queue.task_done()
            self._start_worker(key, queue)

        task.add_done_callback(restart)

    async def _worker(self, key: QueueKey, queue: asyncio.Queue[QueueItem]) -> None:
        """Forward the events of one queue in order."""
        while True:
            item = await queue.get()
            self._current[key] = item
            # On cancellation the item stays in _current for shutdown()
            await self._deliver(item)
            del self._current[key]
            await self._finish(item.event)
            queue.task_done()

    async def _backoff_sleep(self, delay: float) -> None:
        """Wait before retrying after a transient error."""
        await asyncio.sleep(delay)

    def _retry_wait(
        self, error: TransientError, delay: float, remaining: float
    ) -> float:
        """Return the seconds to wait before the next attempt.

        Server provided `retry_after` values are honored, computed backoff
        delays get a random jitter; the result is capped at `backoff_max`
        and the remaining retry horizon, but not below `backoff_min`.
        """
        if error.retry_after is not None:
            wait = error.retry_after
        else:
            wait = delay * random.uniform(1 - self.jitter, 1 + self.jitter)
        wait = min(wait, self.backoff_max, remaining)
        return max(wait, self.backoff_min)

    async def _deliver(self, item: QueueItem) -> None:
        """Forward one event, retrying transient errors with backoff.

        Transient errors are retried until `retry_horizon_minutes` have
        passed since the event was received; it then counts as failed.
        Once an event of a queue hit the horizon, the following events of
        that queue which are older than the horizon fail right away, so
        that a backlog for a target which is down is cleared within about
        one horizon. A migrated target chat is followed right away. Never
        raises, except for cancellation.
        """
        event = item.event
        pair = item.pair
        key = (pair.name, event.platform.other)
        state = self._pair_state.setdefault(pair.name, PairState())
        delay = self.backoff_initial
        horizon = self.config.bridge.retry_horizon_minutes * 60
        migrations = 0
        if key in self._horizon_hit and self.clock() - item.received >= horizon:
            self._fail_horizon(item, self._horizon_hit[key])
            return
        while True:
            if not pair.enabled:
                self._counters["skipped"] += 1
                log.info(
                    "Skipping %s, pair %s removed/disabled in config",
                    safe_event_id(event.event_id),
                    pair.name,
                )
                return
            if self._is_degraded(pair):
                self._counters["skipped"] += 1
                log.info(
                    "Skipping %s, pair %s is degraded",
                    safe_event_id(event.event_id),
                    pair.name,
                )
                return
            try:
                await self._forward(pair, event)
            except TransientError as error:
                self._record_error(pair, error)
                elapsed = self.clock() - item.received
                if elapsed >= horizon:
                    self._horizon_hit[key] = str(error)
                    self._fail_horizon(item, str(error))
                    return
                self._counters["retries"] += 1
                wait = self._retry_wait(error, delay, horizon - elapsed)
                log.warning(
                    "Forwarding %s failed temporarily (%s), retrying in %.1f s",
                    safe_event_id(event.event_id),
                    error,
                    wait,
                )
                await self._backoff_sleep(wait)
                delay = min(delay * 2, self.backoff_max)
                continue
            except ChatMigratedError as error:
                if migrations < 2:
                    migrations += 1
                    await self._apply_migration(
                        pair.telegram_chat_id, int(error.new_chat_id)
                    )
                    continue
                self._counters["failed"] += 1
                self._record_error(pair, error)
                log.error(
                    "Could not forward %s: %s", safe_event_id(event.event_id), error
                )
            except PermanentError as error:
                self._counters["failed"] += 1
                self._record_error(pair, error)
                if _is_chat_unavailable(error):
                    self._degrade(pair, event.platform.other, event, str(error))
                else:
                    log.error(
                        "Could not forward %s: %s", safe_event_id(event.event_id), error
                    )
            except EXPECTED_ERRORS as error:
                self._counters["failed"] += 1
                self._record_error(pair, error)
                log.exception(
                    "Error forwarding %s: %s", safe_event_id(event.event_id), error
                )
            except Exception as error:
                # A bug or an unexpected library error must not stop the
                # worker, or all later messages of the pair would be stuck;
                # log it with traceback and go on with the next event.
                # Repeated ones degrade the pair until a restart.
                self._counters["failed"] += 1
                self._record_error(pair, error)
                log.exception(
                    "Unexpected error forwarding %s", safe_event_id(event.event_id)
                )
                state.unexpected_errors += 1
                if state.unexpected_errors >= self.max_unexpected_errors:
                    self._degrade(
                        pair, event.platform.other, event, INTERNAL_ERROR, recheck=False
                    )
                return
            else:
                self._counters["forwarded"] += 1
                self._horizon_hit.pop(key, None)
            state.unexpected_errors = 0
            return

    def _fail_horizon(self, item: QueueItem, last_error: str) -> None:
        """Count an event as failed because the retry horizon passed."""
        self._counters["failed"] += 1
        log.error(
            "Giving up on %s (pair %s), not forwarded within %d minute(s), "
            "last error: %s",
            safe_event_id(item.event.event_id),
            item.pair.name,
            self.config.bridge.retry_horizon_minutes,
            last_error,
        )

    def _degrade(
        self,
        pair: PairConfig,
        target: Platform,
        event: BridgeEvent,
        reason: str,
        *,
        recheck: bool = True,
    ) -> None:
        """Mark a pair as degraded, e.g. because the bot was removed.

        The whole pair is degraded, not only the failing direction: with
        one chat gone, the pair cannot work as a bridge anyway, and nothing
        can arrive from the unavailable chat. Events of a degraded pair are
        skipped until `recheck_degraded()` finds the chat available again,
        or, for internal errors (`recheck` False), until a restart.
        """
        state = self._pair_state.setdefault(pair.name, PairState())
        if state.degraded is not None:
            return
        state.degraded = Degraded(reason, datetime.now(UTC), target, recheck)
        self._counters["degraded"] += 1
        log.error(
            "Pair %s degraded (event %s): %s; events of this pair are skipped until %s",
            pair.name,
            safe_event_id(event.event_id),
            reason,
            "the chat is available again" if recheck else "the bridge is restarted",
        )

    async def recheck_degraded(self) -> None:
        """Check whether the chats of degraded pairs are available again."""
        for pair in self.config.pairs:
            state = self._pair_state.get(pair.name)
            if state is None or state.degraded is None or not state.degraded.recheck:
                continue
            target = state.degraded.target
            try:
                available = await self.sides[target].chat_available(
                    pair.chat_id(target)
                )
            except TransientError as error:
                log.debug("Re-check of pair %s failed: %s", pair.name, error)
                continue
            except PermanentError as error:
                log.info("Re-check of pair %s failed: %s", pair.name, error)
                continue
            if available:
                state.degraded = None
                log.warning("Pair %s resumed, %s chat available", pair.name, target)

    async def check_health(self) -> None:
        """Check the health of both sides and log changes."""
        for platform, side in self.sides.items():
            try:
                result = await side.health()
                ok, detail = result.ok, result.detail
            except EXPECTED_ERRORS as error:
                ok, detail = False, str(error)
            except Exception as error:
                # Like in the workers: a bug in a side must not stop the
                # health checks; it makes the side count as not ok
                log.exception("Unexpected error checking the %s side", platform)
                ok, detail = False, f"unexpected error: {type(error).__name__}"
            health = self._side_health[platform]
            detail = redact(detail)
            if not ok and health.ok is not False:
                log.error("%s side unhealthy: %s", platform, detail)
            elif ok and health.ok is False:
                log.warning("%s side healthy again: %s", platform, detail)
            health.ok = ok
            # Details can contain exception texts, e.g. with bot tokens
            health.detail = redact(detail)
            health.checked_at = datetime.now(UTC)

    async def _health_loop(self) -> None:
        """Check the side health every `health_interval` seconds."""
        while True:
            await self.check_health()
            await asyncio.sleep(self.health_interval)

    async def _recheck_loop(self) -> None:
        """Re-check degraded pairs every `recheck_interval` seconds."""
        while True:
            await asyncio.sleep(self.recheck_interval)
            await self.recheck_degraded()

    def _is_degraded(self, pair: PairConfig) -> bool:
        """Return True if the pair is currently degraded."""
        state = self._pair_state.get(pair.name)
        return state is not None and state.degraded is not None

    def _record_error(self, pair: PairConfig, error: Exception) -> None:
        """Remember the last error of a pair for status reports."""
        state = self._pair_state.setdefault(pair.name, PairState())
        state.last_error = redact(f"{type(error).__name__}: {error}")
        state.last_error_at = datetime.now(UTC)

    ### Forwarding

    def _max_attachment_size(self, target: Platform) -> int:
        """Return the maximum attachment size in bytes for the target."""
        if target is Platform.SIGNAL:
            return self.config.signal.max_attachment_size_mb * _MB
        return min(self.config.bridge.max_media_size_mb, TELEGRAM_MAX_UPLOAD_MB) * _MB

    async def _mention_resolver(
        self, event: NewMessage | EditMessage
    ) -> Callable[[Sender], Sender | None]:
        """Prefetch the linked users of all mentions in an event.

        Returns a synchronous resolver as needed by the emulation module;
        it returns None for users without a linked account.
        """
        linked: dict[str, Sender | None] = {}
        for mention in event.mentions:
            user = mention.user
            if user.user_id not in linked:
                linked[user.user_id] = await self.store.linked_user(
                    user.platform, user.user_id
                )

        def resolve(user: Sender) -> Sender | None:
            """Return the linked user on the receiving platform, if any."""
            # Users outside the prefetched mentions have no known link
            return linked.get(user.user_id)

        return resolve

    async def _forward(self, pair: PairConfig, event: BridgeEvent) -> None:
        """Forward one event to the other side."""
        match event:
            case NewMessage():
                await self._forward_message(pair, event)
            case EditMessage():
                await self._forward_edit(pair, event)
            case Reaction():
                await self._forward_reaction(pair, event)
            case DeleteMessage():
                await self._forward_delete(pair, event)
            case _:
                raise TypeError(f"unsupported event type {type(event).__name__}")

    async def _side_call[T](self, event: BridgeEvent, call: Awaitable[T]) -> T:
        """Await a call to a side, tracking it for shutdown reports.

        If the call gets cancelled (on shutdown), the event stays recorded
        as "sending", since it may have been delivered partially.
        """
        self._sending.add(event.event_id)
        cancelled = False
        try:
            return await call
        except asyncio.CancelledError:
            cancelled = True
            raise
        finally:
            if not cancelled:
                self._sending.discard(event.event_id)

    async def _first_counterpart(
        self, pair: PairConfig, ref: MessageRef, *, strict: bool
    ) -> MessageRef | None:
        """Return the first counterpart of a message, if known.

        `strict` lookups require an exact match (including the Signal
        author) and are used for edits, deletions and reactions; the
        lenient lookup is only good enough for reply resolution.
        """
        refs = await self.store.find_counterparts(pair.name, ref, strict=strict)
        return refs[0] if refs else None

    async def _forward_message(self, pair: PairConfig, event: NewMessage) -> None:
        """Forward a new message and record the message mapping.

        The first mapping also marks the event as processed, in the same
        transaction. A failure to record the mapping is logged; the event
        still counts as forwarded, since it was delivered.
        """
        target = event.platform.other
        reply_to = None
        reply_to_bridged = False
        if event.reply_to is not None:
            reply_to = await self._first_counterpart(pair, event.reply_to, strict=False)
            if reply_to is None:
                log.info(
                    "Reply target expired/unknown for %s, using quote fallback",
                    safe_event_id(event.event_id),
                )
            else:
                reply_to_bridged = await self.store.is_bridge_message(event.reply_to)
        message = emulation.build_outgoing(
            event,
            target,
            reply_to=reply_to,
            reply_to_bridged=reply_to_bridged,
            resolve_mention=await self._mention_resolver(event),
            max_attachment_size=self._max_attachment_size(target),
        )
        message.idempotency_key = event.event_id
        refs = await self._side_call(
            event, self.sides[target].send_message(pair.chat_id(target), message)
        )
        if not refs:
            raise PermanentError(f"{target} side returned no message refs")
        expires_at = None
        if event.expires_in is not None:
            expires_at = event.timestamp + timedelta(seconds=event.expires_in)
        try:
            await self.store.add_mapping(
                pair.name,
                event.platform,
                event.source,
                refs,
                event_id=event.event_id,
                expires_at=expires_at,
            )
            self._marked.add(event.event_id)
            for source in event.extra_sources:
                await self.store.add_mapping(
                    pair.name, event.platform, source, refs, expires_at=expires_at
                )
        except (StoreError, sqlite3.Error, ValueError) as error:
            log.error(
                "Forwarded %s, but recording the message mapping failed: %s",
                safe_event_id(event.event_id),
                error,
            )
        log.debug("Forwarded %s as %s", safe_event_id(event.event_id), refs)

    async def _forward_edit(self, pair: PairConfig, event: EditMessage) -> None:
        """Forward an edit to the counterpart carrying the text.

        The sides return the ref carrying the text or caption first, so
        the first counterpart is edited; the side decides how to edit it
        (text or caption).
        """
        refs = await self.store.find_counterparts(pair.name, event.target, strict=True)
        if not refs:
            log.info(
                "Edit target expired/unknown for %s, edit not forwarded",
                safe_event_id(event.event_id),
            )
            return
        target = event.platform.other
        message = emulation.build_edit(
            event, target, resolve_mention=await self._mention_resolver(event)
        )
        await self._side_call(event, self.sides[target].edit_message(refs[0], message))

    async def _forward_reaction(self, pair: PairConfig, event: Reaction) -> None:
        """Forward a reaction natively or as an emulated reply."""
        ref = await self._first_counterpart(pair, event.target, strict=True)
        if ref is None:
            log.info(
                "Reaction target expired/unknown for %s, not forwarded",
                safe_event_id(event.event_id),
            )
            return
        target = event.platform.other
        side = self.sides[target]
        sender_id = event.sender.user_id
        if event.remove:
            emulated = await self.store.find_emulated_reaction(
                pair.name, ref, sender_id, event.emoji, strict=True
            )
            if emulated is not None:
                # Delete first, then forget, so that a retry finds it again
                await self._delete_ref(side, emulated, event)
                await self.store.pop_emulated_reaction(
                    pair.name, ref, sender_id, event.emoji, strict=True
                )
            elif not await self._side_call(
                event,
                side.send_reaction(ref, event.emoji, remove=True, sender_id=sender_id),
            ):
                log.debug(
                    "Removed reaction of %s has no counterpart, ignored",
                    safe_event_id(event.event_id),
                )
            return
        if await self._side_call(
            event, side.send_reaction(ref, event.emoji, sender_id=sender_id)
        ):
            return
        message = emulation.reaction_message(
            event.sender, event.emoji, target, reply_to=ref
        )
        message.idempotency_key = f"{event.event_id}:reaction"
        refs = await self._side_call(
            event, side.send_message(pair.chat_id(target), message)
        )
        if not refs:
            raise PermanentError(f"{target} side returned no message refs")
        await self.store.add_emulated_reaction(
            pair.name, ref, sender_id, event.emoji, refs[0]
        )
        await self.store.claim_event(event.event_id)
        self._marked.add(event.event_id)

    async def _delete_ref(
        self, side: Side, ref: MessageRef, event: BridgeEvent
    ) -> None:
        """Delete a message; a non chat level permanent error means gone."""
        try:
            await self._side_call(event, side.delete_message(ref))
        except PermanentError as error:
            if _is_chat_unavailable(error):
                raise
            log.debug(
                "Message of %s already gone: %s", safe_event_id(event.event_id), error
            )

    async def _forward_delete(self, pair: PairConfig, event: DeleteMessage) -> None:
        """Delete all counterparts of a deleted message.

        Deleted refs are remembered across retries, so that a retry after
        a temporary failure continues with the remaining ones.

        A `/delete` command on Telegram (whose Bot API does not report
        deletions) also deletes the target on Telegram, after its copies
        on Signal, so that the target stays for another try if Signal
        fails, plus the other parts of its album, which map to the same
        copies.
        """
        if await self.store.is_bridge_message(event.target):
            log.debug(
                "Deleted message of %s was sent by the bridge",
                safe_event_id(event.event_id),
            )
            return
        refs = await self.store.find_counterparts(pair.name, event.target, strict=True)
        if not refs:
            log.info(
                "Deletion target expired/unknown for %s, not forwarded",
                safe_event_id(event.event_id),
            )
        side = self.sides[event.platform.other]
        deleted = self._deleted.setdefault(event.event_id, set())
        for ref in refs:
            if ref in deleted:
                continue
            await self._delete_ref(side, ref, event)
            deleted.add(ref)
        if event.platform is not Platform.TELEGRAM:
            return
        own = [event.target]
        for ref in refs:
            for sibling in await self.store.find_counterparts(pair.name, ref):
                if sibling not in own:
                    own.append(sibling)
        for ref in own:
            if ref not in deleted:
                await self._delete_on_telegram(ref, event)
                deleted.add(ref)

    async def _delete_on_telegram(self, ref: MessageRef, event: DeleteMessage) -> None:
        """Delete a message on Telegram for a `/delete` command (best effort).

        Failures are logged and never retried or held against the pair:
        the copies on Signal are gone already, and the command is handled
        in the queue towards Signal.
        """
        try:
            await self._side_call(
                event, self.sides[Platform.TELEGRAM].delete_message(ref)
            )
        except BridgeError as error:
            log.warning(
                "Could not delete Telegram message %s for %s (does the bot have"
                " the right to delete messages, and is the message younger than"
                " 48 hours?): %s",
                ref.message_id,
                safe_event_id(event.event_id),
                error,
            )

    ### Maintenance

    async def _migrate_chat(self, event: ChatMigrated) -> None:
        """Handle a migration event of an upgraded Telegram group."""
        await self._apply_migration(int(event.old_chat_id), int(event.new_chat_id))

    async def _apply_migration(self, old_id: int, new_id: int) -> None:
        """Move the pairs using Telegram chat `old_id` to `new_id`."""
        pairs = [p for p in self.config.pairs if p.telegram_chat_id == old_id]
        if not pairs:
            if any(p.telegram_chat_id == new_id for p in self.config.pairs):
                log.debug("Chat %s already migrated to %s", old_id, new_id)
            else:
                log.warning("Ignoring migration of unknown Telegram chat %s", old_id)
            return
        # A no-op in the store: message IDs restart in the supergroup and
        # would collide with the old ones, so the old mappings stay under
        # the old chat ID and earlier messages cannot be referenced
        await self.store.migrate_chat(str(old_id), str(new_id))
        for pair in pairs:
            pair.telegram_chat_id = new_id
            # The new chat ID may well work, so give the pair a new chance
            state = self._pair_state.setdefault(pair.name, PairState())
            if state.degraded is not None and state.degraded.recheck:
                state.degraded = None
        log.warning(
            "Telegram chat %s migrated to %s (pair %s); earlier messages "
            "can no longer be referenced",
            old_id,
            new_id,
            ", ".join(p.name for p in pairs),
        )
        if self.config_file is None:
            log.warning("No config file given, update telegram_chat_id manually")
            return
        self._pending_migrations[old_id] = new_id
        await self._save_pending_migrations()

    def _save_migration(self, old_id: int, new_id: int) -> None:
        """Replace a Telegram chat ID in the config file (blocking).

        Edits the current file contents under the config file lock, never
        the startup snapshot, so that changes made meanwhile (e.g. a
        removed pair) are kept. Raises `ConfigError` if the lock cannot be
        taken within `config_lock_timeout` seconds.
        """
        with self.config_file.locked(timeout=self.config_lock_timeout):
            self.config_file.replace_telegram_chat_id(old_id, new_id)

    async def _save_pending_migrations(self) -> bool:
        """Save pending chat migrations to the config file, in order.

        Runs in a thread, so the file lock never blocks the event loop.
        Failures are logged and retried on the next config reload tick.
        Serialized by a lock, since migrations and reload ticks can call
        it concurrently. Returns True if nothing is pending any more.
        """
        async with self._migration_lock:
            while self._pending_migrations:
                old_id, new_id = next(iter(self._pending_migrations.items()))
                try:
                    await asyncio.to_thread(self._save_migration, old_id, new_id)
                except (ConfigError, OSError) as error:
                    # Logged as WARNING once per migration, then at DEBUG
                    level = logging.DEBUG
                    if old_id not in self._migration_warned:
                        self._migration_warned.add(old_id)
                        level = logging.WARNING
                    log.log(
                        level,
                        "Could not save migration of Telegram chat %s to %s in "
                        "the config file, retrying later: %s",
                        old_id,
                        new_id,
                        error,
                    )
                    return False
                self._pending_migrations.pop(old_id, None)
                self._migration_warned.discard(old_id)
                log.info("Saved migration of Telegram chat %s to %s", old_id, new_id)
            return True

    @staticmethod
    def _pair_key(pair: PairConfig) -> tuple[str, int, str]:
        """Return the identity of a pair: its name and both chat IDs."""
        return pair.name, pair.telegram_chat_id, pair.signal_group_id

    async def reload_config(self) -> None:
        """Apply pair removals and disables from the config file.

        Pairs removed or disabled in the file (matched by name and both
        chat IDs, so a renamed pair counts as removed) are disabled right
        away, also for already queued events. Additions, enables and other
        changes need a restart; they are logged once. An invalid or
        unreadable file is reported once (until it changes) and the
        current config is kept. Pending chat migrations are saved first;
        if one is still pending (e.g. the file is locked), its old chat ID
        in the file is mapped to the new one before comparing, so that the
        migrating pair is not taken for a removed one, while removals and
        disables still apply right away.
        """
        if self.config_file is None:
            return
        await self._save_pending_migrations()
        try:
            new = await asyncio.to_thread(load_config, self.config_file.path)
        except (ConfigError, OSError) as error:
            # E.g. a half-edited or unreadable file: pairs missing from it
            # must not count as removals
            notice = f"invalid: {error}"
            if notice != self._config_notice:
                self._config_notice = notice
                log.error("Config file %s, keeping the current config", notice)
            return
        new_pairs = {}
        for pair in new.pairs:
            migrated = self._pending_migrations.get(pair.telegram_chat_id)
            if migrated is not None:
                pair = pair.model_copy(update={"telegram_chat_id": migrated})
            new_pairs[self._pair_key(pair)] = pair
        for pair in self.config.pairs:
            match = new_pairs.get(self._pair_key(pair))
            if pair.enabled and (match is None or not match.enabled):
                pair.enabled = False
                log.info("Pair %s removed/disabled in config, stopped", pair.name)
        current = {self._pair_key(pair): pair for pair in self.config.pairs}
        changed = new.model_dump(exclude={"pairs"}) != self.config.model_dump(
            exclude={"pairs"}
        ) or any(
            key not in current or current[key].model_dump() != pair.model_dump()
            for key, pair in new_pairs.items()
        )
        notice = "changed" if changed else None
        if changed and notice != self._config_notice:
            log.info("Config changed: restart to apply additions/changes")
        self._config_notice = notice

    async def _config_loop(self) -> None:
        """Check the config file every `config_reload_interval` seconds."""
        while True:
            await asyncio.sleep(self.config_reload_interval)
            await self._guarded("Checking the config file", self.reload_config())

    async def _guarded(self, description: str, call: Awaitable[None]) -> None:
        """Run a periodic maintenance call, logging but surviving errors."""
        try:
            await call
        except EXPECTED_ERRORS:
            log.exception("%s failed", description)
        except Exception:
            # Like in the workers: keep the periodic task alive on
            # unexpected errors, so its work does not pile up silently
            log.exception("Unexpected error: %s failed", description)

    async def _purge(self) -> None:
        """Purge expired message map entries."""
        count = await self.store.purge_expired(self.config.bridge.retention_days)
        log.info("Purged %d expired message map entries", count)

    async def _purge_loop(self) -> None:
        """Purge expired message map entries once a day."""
        while True:
            await self._guarded("Purging expired entries", self._purge())
            await asyncio.sleep(self.purge_interval)

    async def sweep_expirations(self) -> None:
        """Delete the copies of disappearing messages whose timer ran out.

        Driven purely by the expiry times in the store, so expiries which
        passed while the bridge was down are handled by the first sweep.
        Best effort: permanent failures (no rights, message too old) are
        logged once and given up, temporary ones are retried on the next
        sweeps up to `max_expiry_attempts` times. Already deleted copies
        are skipped on retries.
        """
        for expiration in await self.store.due_expirations():
            side = self.sides[expiration.origin.other]
            key = (expiration.pair, expiration.source)
            deleted = self._expiry_deleted.setdefault(key, set())
            retry = False
            for ref in expiration.targets:
                if ref in deleted:
                    continue
                try:
                    await side.delete_message(ref)
                except TransientError as error:
                    retry = True
                    log.debug("Deleting expired message failed: %s", error)
                    break
                except PermanentError as error:
                    # Also the case for messages deleted already; logged
                    # once, since the expiry gets finished below
                    log.warning(
                        "Could not delete expired message in pair %s, giving up: %s",
                        expiration.pair,
                        error,
                    )
                except Exception:
                    # Counts as a failed attempt; the sweep goes on with
                    # the next expiry
                    retry = True
                    log.exception(
                        "Unexpected error deleting expired message in pair %s",
                        expiration.pair,
                    )
                    break
                deleted.add(ref)
            if retry:
                given_up = not await self.store.fail_expiration(
                    expiration.pair,
                    expiration.source,
                    max_attempts=self.max_expiry_attempts,
                )
            else:
                given_up = False
            if not retry or given_up:
                del self._expiry_deleted[key]
            if not retry:
                await self.store.finish_expiration(expiration.pair, expiration.source)
                self._counters["expired"] += 1
            elif given_up:
                self._counters["expiry_failed"] += 1
                log.warning(
                    "Giving up deleting an expired message in pair %s after "
                    "%d attempts",
                    expiration.pair,
                    self.max_expiry_attempts,
                )

    async def _expiry_loop(self) -> None:
        """Sweep for expired messages every `expiry_interval` seconds."""
        while True:
            await self._guarded("Deleting expired messages", self.sweep_expirations())
            await asyncio.sleep(self.expiry_interval)
