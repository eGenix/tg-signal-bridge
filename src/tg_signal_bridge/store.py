"""SQLite store for the bridge state.

The store keeps:

- the processed event IDs, which prevent duplicate forwards and echoes,
  e.g. after a restart
- the message map: which native messages the bridge created for which
  source message, per group pair; this makes replies, edits, deletions and
  reactions work across the bridge
- emulated reactions, so that removing a reaction can delete the emulated
  reply message again
- the user map (known users and Telegram <-> Signal user links)

No message content is stored. All timestamps are UTC, stored as ISO 8601
strings with a fixed format so that they sort correctly as text.

Schema versioning and compatibility:

- the schema version lives in `PRAGMA user_version`; `MIGRATIONS` lists one
  function per schema version, applied in order, each in a transaction
- migrations are additive only (new tables, columns with defaults,
  indexes), so that older code can keep using a newer database
- the `meta` table holds a `compat_version`: the oldest code schema
  version which can still use the database; a migration which breaks
  older code has to raise it (`COMPAT_VERSION`)
- code opening a database with a newer schema accepts it if its own
  `SCHEMA_VERSION` is at least the database's `compat_version`, leaves the
  schema untouched and refuses otherwise
"""

import asyncio
import logging
import os
import urllib.parse
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Self

import aiosqlite

from .model import BridgeError, MessageRef, Platform, Sender

log = logging.getLogger(__name__)

_TIME_FORMAT = "%Y-%m-%dT%H:%M:%S.%fZ"

type Migration = Callable[[aiosqlite.Connection], Awaitable[None]]

#: File mode for the database and its WAL/SHM files
DB_FILE_MODE = 0o600


class StoreError(BridgeError):
    """The database cannot be used, e.g. because of a schema mismatch."""


@dataclass(frozen=True, slots=True)
class Expiration:
    """A mapping whose disappearing message timer has run out."""

    pair: str
    # Platform of the source message
    origin: Platform
    source: MessageRef
    # The copies sent by the bridge, in send order
    targets: tuple[MessageRef, ...]
    # Failed deletion attempts so far
    attempts: int


def _timestamp(value: datetime | None = None) -> str:
    """Return `value` (default: now) as sortable UTC timestamp string."""
    if value is None:
        value = datetime.now(UTC)
    if value.tzinfo is None:
        raise ValueError("naive datetime values are not supported")
    return value.astimezone(UTC).strftime(_TIME_FORMAT)


async def _uncancellable[T](awaitable: Awaitable[T]) -> T:
    """Await `awaitable` to completion, even if the caller gets cancelled.

    Used for BEGIN, COMMIT and ROLLBACK: abandoning them halfway would
    leave the shared connection in an unknown transaction state. A cancel
    received while waiting is re-raised once the operation has finished.
    """
    task = asyncio.ensure_future(awaitable)
    cancelled = False
    while not task.done():
        try:
            # asyncio.wait() does not cancel the task when we get cancelled
            await asyncio.wait({task})
        except asyncio.CancelledError:
            cancelled = True
    if cancelled:
        if not task.cancelled():
            # Mark a possible exception as retrieved; the cancel wins
            task.exception()
        raise asyncio.CancelledError
    return task.result()


### Schema migrations

# Frozen copy of the platform values used in the CHECK constraints of
# schema version 1 (a test pins it to `Platform`)
V1_PLATFORMS = ("telegram", "signal")
_V1_PLATFORMS_SQL = ", ".join(f"'{value}'" for value in V1_PLATFORMS)

_V1_STATEMENTS = (
    """
    CREATE TABLE meta (
        key TEXT PRIMARY KEY,
        value TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE processed_events (
        event_id TEXT PRIMARY KEY,
        processed_at TEXT NOT NULL
    )
    """,
    "CREATE INDEX ix_processed_events_processed_at ON processed_events (processed_at)",
    f"""
    CREATE TABLE message_map (
        id INTEGER PRIMARY KEY,
        pair TEXT NOT NULL,
        origin TEXT NOT NULL
            CONSTRAINT ck_message_map_origin CHECK (origin IN ({_V1_PLATFORMS_SQL})),
        telegram_chat_id TEXT NOT NULL,
        telegram_message_id TEXT NOT NULL,
        signal_group_id TEXT NOT NULL,
        signal_timestamp TEXT NOT NULL,
        signal_author TEXT,
        send_order INTEGER NOT NULL,
        created_at TEXT NOT NULL,
        -- Disappearing message timer: when the copies have to be deleted;
        -- NULL when there is none or the expiry is done (or given up)
        expires_at TEXT,
        expire_attempts INTEGER NOT NULL DEFAULT 0
            CONSTRAINT ck_message_map_expire_attempts
            CHECK (expire_attempts >= 0)
    )
    """,
    (
        "CREATE INDEX ix_message_map_telegram"
        " ON message_map (telegram_chat_id, telegram_message_id)"
    ),
    (
        "CREATE INDEX ix_message_map_signal"
        " ON message_map (signal_group_id, signal_timestamp)"
    ),
    "CREATE INDEX ix_message_map_created_at ON message_map (created_at)",
    (
        "CREATE INDEX ix_message_map_expires_at ON message_map (expires_at)"
        " WHERE expires_at IS NOT NULL"
    ),
    # Makes add_mapping() idempotent; NULL authors compare equal here
    (
        "CREATE UNIQUE INDEX ux_message_map_entry ON message_map (pair,"
        " telegram_chat_id, telegram_message_id, signal_group_id,"
        " signal_timestamp, COALESCE(signal_author, ''))"
    ),
    f"""
    CREATE TABLE emulated_reactions (
        id INTEGER PRIMARY KEY,
        pair TEXT NOT NULL,
        target_platform TEXT NOT NULL
            CONSTRAINT ck_emulated_reactions_target_platform
            CHECK (target_platform IN ({_V1_PLATFORMS_SQL})),
        target_chat_id TEXT NOT NULL,
        target_message_id TEXT NOT NULL,
        target_author TEXT,
        sender_id TEXT NOT NULL,
        emoji TEXT NOT NULL,
        emulated_platform TEXT NOT NULL
            CONSTRAINT ck_emulated_reactions_emulated_platform
            CHECK (emulated_platform IN ({_V1_PLATFORMS_SQL})),
        emulated_chat_id TEXT NOT NULL,
        emulated_message_id TEXT NOT NULL,
        emulated_author TEXT,
        created_at TEXT NOT NULL
    )
    """,
    (
        "CREATE INDEX ix_emulated_reactions_target"
        " ON emulated_reactions (target_chat_id, target_message_id)"
    ),
    (
        "CREATE INDEX ix_emulated_reactions_emulated"
        " ON emulated_reactions (emulated_chat_id, emulated_message_id)"
    ),
    "CREATE INDEX ix_emulated_reactions_created_at ON emulated_reactions (created_at)",
    f"""
    CREATE TABLE users (
        platform TEXT NOT NULL
            CONSTRAINT ck_users_platform CHECK (platform IN ({_V1_PLATFORMS_SQL})),
        user_id TEXT NOT NULL,
        display_name TEXT NOT NULL,
        username TEXT,
        last_seen TEXT NOT NULL,
        PRIMARY KEY (platform, user_id)
    )
    """,
    "CREATE INDEX ix_users_last_seen ON users (last_seen)",
    """
    CREATE TABLE user_links (
        telegram_platform TEXT NOT NULL DEFAULT 'telegram'
            CONSTRAINT ck_user_links_telegram_platform
            CHECK (telegram_platform = 'telegram'),
        telegram_user_id TEXT NOT NULL UNIQUE,
        signal_platform TEXT NOT NULL DEFAULT 'signal'
            CONSTRAINT ck_user_links_signal_platform
            CHECK (signal_platform = 'signal'),
        signal_user_id TEXT NOT NULL UNIQUE,
        created_at TEXT NOT NULL,
        PRIMARY KEY (telegram_user_id, signal_user_id),
        FOREIGN KEY (telegram_platform, telegram_user_id)
            REFERENCES users (platform, user_id) ON DELETE CASCADE,
        FOREIGN KEY (signal_platform, signal_user_id)
            REFERENCES users (platform, user_id) ON DELETE CASCADE
    )
    """,
)


async def _migrate_v1(db: aiosqlite.Connection) -> None:
    """Create the initial schema."""
    for statement in _V1_STATEMENTS:
        await db.execute(statement)


#: Migration functions; entry N-1 upgrades the schema to version N
MIGRATIONS: tuple[Migration, ...] = (_migrate_v1,)
SCHEMA_VERSION = len(MIGRATIONS)
#: Oldest code schema version which can use a database at SCHEMA_VERSION
COMPAT_VERSION = 1

#: Tables holding bridge data (reported by `Store.stats()`)
DATA_TABLES = frozenset(
    {"processed_events", "message_map", "emulated_reactions", "users", "user_links"}
)
#: Tables and indexes the current schema has to provide
EXPECTED_TABLES = DATA_TABLES | {"meta"}
EXPECTED_INDEXES = frozenset(
    {
        "ix_processed_events_processed_at",
        "ux_message_map_entry",
        "ix_message_map_expires_at",
        "ix_users_last_seen",
        "ix_message_map_telegram",
        "ix_message_map_signal",
        "ix_message_map_created_at",
        "ix_emulated_reactions_target",
        "ix_emulated_reactions_emulated",
        "ix_emulated_reactions_created_at",
    }
)


### Store


class Store:
    """Async SQLite store; use as async context manager or call `open()`.

    One connection is shared by all coroutines; a lock serializes access,
    so that transactions of different coroutines do not interleave.
    """

    # Path of the SQLite database file
    path: Path
    # Open connection; None while the store is closed
    _db: aiosqlite.Connection | None = None
    # Lock serializing database access; created in the constructor
    _lock: asyncio.Lock | None = None
    # Open the database read-only, without creating or migrating it
    readonly: bool = False

    def __init__(self, path: Path | str, *, readonly: bool = False) -> None:
        """Create a store for the database file at `path`.

        With `readonly`, the database is opened read-only (SQLite
        `mode=ro`): it is neither created nor migrated, and opening fails
        if the schema does not match. Used by read-only CLI commands.
        """
        self.path = Path(path)
        if readonly:
            self.readonly = True
        self._lock = asyncio.Lock()

    async def __aenter__(self) -> Self:
        """Open the store."""
        await self.open()
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        """Close the store."""
        await self.close()

    @property
    def db(self) -> aiosqlite.Connection:
        """The open database connection."""
        if self._db is None:
            raise StoreError(f"store {self.path} is not open")
        return self._db

    async def open(self) -> None:
        """Open the database, configure it and apply pending migrations."""
        if self._db is not None:
            return
        if self.readonly:
            await self._open_readonly()
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if not self.path.exists():
            # Create the file with restrictive permissions
            self.path.touch(mode=DB_FILE_MODE)
        db = await aiosqlite.connect(self.path, isolation_level=None)
        try:
            async with db.execute("PRAGMA journal_mode = WAL") as cursor:
                row = await cursor.fetchone()
            if row is None or str(row[0]).lower() != "wal":
                raise StoreError(
                    f"cannot enable WAL mode for {self.path} (got {row!r})"
                )
            await db.execute("PRAGMA foreign_keys = ON")
            await db.execute("PRAGMA synchronous = NORMAL")
            await db.execute("PRAGMA busy_timeout = 5000")
            self._db = db
            await self._migrate()
            await self._check_schema()
            self._restrict_permissions()
        except BaseException:
            self._db = None
            await db.close()
            raise
        log.debug("Opened store %s (schema version %d)", self.path, SCHEMA_VERSION)

    async def _open_readonly(self) -> None:
        """Open the database read-only; refuse databases needing migration."""
        if not self.path.exists():
            raise StoreError(f"database not found: {self.path}")
        uri = f"file:{urllib.parse.quote(str(self.path.absolute()))}?mode=ro"
        db = await aiosqlite.connect(uri, uri=True, isolation_level=None)
        try:
            await db.execute("PRAGMA busy_timeout = 5000")
            self._db = db
            version = await self._user_version()
            if version < SCHEMA_VERSION:
                raise StoreError(
                    f"database {self.path} has schema version {version} and"
                    f" needs a migration to {SCHEMA_VERSION}; start the bridge"
                    " (or run a writing command) first"
                )
            if version > SCHEMA_VERSION:
                compat = await self._compat_version()
                if compat is None or compat > SCHEMA_VERSION:
                    raise StoreError(
                        f"database {self.path} has schema version {version},"
                        f" which is newer than the supported {SCHEMA_VERSION}"
                    )
            await self._check_schema()
        except BaseException:
            self._db = None
            await db.close()
            raise

    async def close(self) -> None:
        """Close the database connection."""
        if self._db is not None:
            db, self._db = self._db, None
            await db.close()

    def _restrict_permissions(self) -> None:
        """Set mode 0600 on the database and its WAL/SHM files."""
        for suffix in ("", "-wal", "-shm"):
            file = self.path.with_name(self.path.name + suffix)
            if file.exists() and (file.stat().st_mode & 0o777) != DB_FILE_MODE:
                os.chmod(file, DB_FILE_MODE)

    async def _user_version(self) -> int:
        """Return the schema version stored in the database."""
        async with self.db.execute("PRAGMA user_version") as cursor:
            row = await cursor.fetchone()
        return int(row[0])

    async def _migrate(self) -> None:
        """Apply all pending migrations, each in its own transaction."""
        version = await self._user_version()
        if version > SCHEMA_VERSION:
            compat = await self._compat_version()
            if compat is None or compat > SCHEMA_VERSION:
                raise StoreError(
                    f"database {self.path} has schema version {version}"
                    f" (needs code schema >= {compat}), which is newer than"
                    f" the supported version {SCHEMA_VERSION}"
                )
            log.warning(
                "Store %s has the newer schema version %d; using it in"
                " compatibility mode (own version %d)",
                self.path,
                version,
                SCHEMA_VERSION,
            )
            return
        for new_version in range(version + 1, SCHEMA_VERSION + 1):
            log.info("Migrating store %s to schema version %d", self.path, new_version)
            async with self.transaction() as db:
                await MIGRATIONS[new_version - 1](db)
                # PRAGMA does not accept parameters; the value is an int
                await db.execute(f"PRAGMA user_version = {int(new_version)}")
                if new_version == SCHEMA_VERSION:
                    await db.execute(
                        "INSERT INTO meta (key, value) VALUES ('compat_version', ?)"
                        " ON CONFLICT (key) DO UPDATE SET value = excluded.value",
                        (str(COMPAT_VERSION),),
                    )

    async def _compat_version(self) -> int | None:
        """Return the compat version stored in the database, if any."""
        async with self.db.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'meta'"
        ) as cursor:
            if await cursor.fetchone() is None:
                return None
        async with self.db.execute(
            "SELECT value FROM meta WHERE key = 'compat_version'"
        ) as cursor:
            row = await cursor.fetchone()
        return None if row is None else int(row[0])

    async def _check_schema(self) -> None:
        """Verify that all expected tables and indexes exist."""
        async with self.db.execute(
            "SELECT type, name FROM sqlite_master WHERE type IN ('table', 'index')"
        ) as cursor:
            rows = await cursor.fetchall()
        tables = {name for kind, name in rows if kind == "table"}
        indexes = {name for kind, name in rows if kind == "index"}
        missing = sorted((EXPECTED_TABLES - tables) | (EXPECTED_INDEXES - indexes))
        if missing:
            raise StoreError(
                f"database {self.path} misses schema objects: {', '.join(missing)}"
            )

    @asynccontextmanager
    async def transaction(self) -> AsyncIterator[aiosqlite.Connection]:
        """Run a write transaction; rolled back if the block raises.

        BEGIN, COMMIT and ROLLBACK always run to completion while the lock
        is held, also when the caller gets cancelled, so that no transaction
        is left open on the shared connection.
        """
        db = self.db
        async with self._lock:
            try:
                await _uncancellable(db.execute("BEGIN IMMEDIATE"))
                yield db
                await _uncancellable(db.commit())
            except BaseException:
                if db.in_transaction:
                    await _uncancellable(db.rollback())
                raise

    async def _fetchall(self, sql: str, params: tuple | dict = ()) -> list:
        """Run a read query and return all rows."""
        db = self.db
        async with self._lock, db.execute(sql, params) as cursor:
            return list(await cursor.fetchall())

    async def _fetchone(self, sql: str, params: tuple | dict = ()) -> tuple | None:
        """Run a read query and return the first row, if any."""
        rows = await self._fetchall(sql, params)
        return rows[0] if rows else None

    ### Processed events

    async def claim_event(self, event_id: str) -> bool:
        """Record `event_id`; return False if it was processed before."""
        async with self.transaction() as db:
            cursor = await db.execute(
                "INSERT OR IGNORE INTO processed_events (event_id, processed_at)"
                " VALUES (?, ?)",
                (event_id, _timestamp()),
            )
            return cursor.rowcount == 1

    async def is_processed(self, event_id: str) -> bool:
        """Return True if `event_id` was processed; records nothing."""
        row = await self._fetchone(
            "SELECT 1 FROM processed_events WHERE event_id = ?", (event_id,)
        )
        return row is not None

    async def unclaim_event(self, event_id: str) -> None:
        """Forget `event_id`, so that a redelivered event gets forwarded.

        Used on shutdown for events which were claimed but not delivered.
        """
        async with self.transaction() as db:
            await db.execute(
                "DELETE FROM processed_events WHERE event_id = ?", (event_id,)
            )

    ### Message map

    async def add_mapping(
        self,
        pair: str,
        origin: Platform,
        source: MessageRef,
        targets: list[MessageRef],
        *,
        event_id: str | None = None,
        expires_at: datetime | None = None,
    ) -> None:
        """Record that the bridge sent `targets` for `source` in `pair`.

        If `event_id` is given, it is marked as processed in the same
        transaction, so that a crash leaves either both or neither.

        `expires_at` (timezone aware) is the end of a disappearing message
        timer; the mapping is then returned by `due_expirations()` and kept
        by `purge_expired()` until the expiry is finished or given up.

        `source` lives on `origin`, the targets on the other platform; they
        are stored in the given (send) order. Raises `ValueError` if
        `targets` is empty or a ref is on the wrong platform.
        """
        if not targets:
            raise ValueError(f"no target messages for {source}")
        if source.platform is not origin:
            raise ValueError(f"source {source} is not on {origin}")
        for target in targets:
            if target.platform is not origin.other:
                raise ValueError(f"target {target} is not on {origin.other}")
            if target.platform is Platform.SIGNAL and target.author is None:
                raise ValueError(f"Signal target {target} has no author")
        created_at = _timestamp()
        expires = None if expires_at is None else _timestamp(expires_at)
        rows = []
        for order, target in enumerate(targets):
            if origin is Platform.TELEGRAM:
                telegram, signal = source, target
            else:
                telegram, signal = target, source
            rows.append(
                (
                    pair,
                    origin.value,
                    telegram.chat_id,
                    telegram.message_id,
                    signal.chat_id,
                    signal.message_id,
                    signal.author,
                    order,
                    created_at,
                    expires,
                )
            )
        async with self.transaction() as db:
            if event_id is not None:
                await db.execute(
                    "INSERT OR IGNORE INTO processed_events (event_id, processed_at)"
                    " VALUES (?, ?)",
                    (event_id, created_at),
                )
            await db.executemany(
                "INSERT OR IGNORE INTO message_map (pair, origin, telegram_chat_id,"
                " telegram_message_id, signal_group_id, signal_timestamp,"
                " signal_author, send_order, created_at, expires_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                rows,
            )

    @staticmethod
    def _match(ref: MessageRef, prefix: str, strict: bool) -> tuple[str, tuple] | None:
        """Return a WHERE condition and params matching `ref`.

        `prefix` selects the columns: "telegram"/"signal" for the message
        map, "target"/"emulated" for emulated reactions. For Signal refs,
        the author has to match the stored author; without an author in
        `ref`, any author matches unless `strict` is set, in which case
        None is returned (nothing can match).
        """
        if prefix == "telegram":
            chat, message, author = (
                "telegram_chat_id",
                "telegram_message_id",
                None,
            )
        elif prefix == "signal":
            chat, message, author = (
                "signal_group_id",
                "signal_timestamp",
                "signal_author",
            )
        else:
            chat, message, author = (
                f"{prefix}_chat_id",
                f"{prefix}_message_id",
                f"{prefix}_author",
            )
        condition = f"{chat} = ? AND {message} = ?"
        params: tuple = (ref.chat_id, ref.message_id)
        if author is None or ref.platform is Platform.TELEGRAM:
            return condition, params
        if ref.author is None:
            return None if strict else (condition, params)
        return f"{condition} AND {author} = ?", (*params, ref.author)

    async def find_counterparts(
        self, pair: str, ref: MessageRef, *, strict: bool = False
    ) -> list[MessageRef]:
        """Return the refs on the other platform mapped to `ref`, in send order.

        Works in both directions, i.e. for source and for target refs. For
        Signal refs without author, all authors match unless `strict` is
        set, in which case nothing matches.
        """
        match = self._match(ref, ref.platform.value, strict)
        if match is None:
            return []
        condition, params = match
        if ref.platform is Platform.TELEGRAM:
            columns = "signal_group_id, signal_timestamp, signal_author"
        else:
            columns = "telegram_chat_id, telegram_message_id, NULL"
        rows = await self._fetchall(
            f"SELECT {columns} FROM message_map WHERE pair = ? AND {condition}"
            " ORDER BY id, send_order",
            (pair, *params),
        )
        other = ref.platform.other
        result: list[MessageRef] = []
        for chat_id, message_id, author in rows:
            counterpart = MessageRef(other, chat_id, message_id, author)
            if counterpart not in result:
                result.append(counterpart)
        return result

    async def is_bridge_message(self, ref: MessageRef) -> bool:
        """Return True if `ref` is a message sent by the bridge.

        Matching is always strict: the bridge's own Signal messages are
        stored with their author, so Signal refs without author never match.
        """
        mapped = self._match(ref, ref.platform.value, strict=True)
        emulated = self._match(ref, "emulated", strict=True)
        if mapped is None or emulated is None:
            return False
        row = await self._fetchone(
            f"SELECT 1 FROM message_map WHERE origin = ? AND {mapped[0]}"
            " UNION ALL"
            f" SELECT 1 FROM emulated_reactions WHERE emulated_platform = ?"
            f" AND {emulated[0]}"
            " LIMIT 1",
            (ref.platform.other.value, *mapped[1], ref.platform.value, *emulated[1]),
        )
        return row is not None

    ### Disappearing messages

    @staticmethod
    def _source_condition(source: MessageRef) -> tuple[str, tuple]:
        """Return a condition matching mapping rows with exactly `source`.

        Unlike `_match()`, a Signal author of None only matches NULL.
        """
        if source.platform is Platform.TELEGRAM:
            return (
                "origin = ? AND telegram_chat_id = ? AND telegram_message_id = ?",
                (source.platform.value, source.chat_id, source.message_id),
            )
        return (
            (
                "origin = ? AND signal_group_id = ? AND signal_timestamp = ?"
                " AND signal_author IS ?"
            ),
            (source.platform.value, source.chat_id, source.message_id, source.author),
        )

    async def due_expirations(
        self, now: datetime | None = None, limit: int = 100
    ) -> list[Expiration]:
        """Return up to `limit` pending expirations due at `now`.

        `now` defaults to the current time; all expiries in the past are
        due, also those which passed while the bridge was down. The oldest
        come first.
        """
        if limit < 1:
            raise ValueError("limit must be at least 1")
        cutoff = _timestamp(now)
        sources = await self._fetchall(
            "SELECT pair, origin,"
            " CASE origin WHEN 'telegram' THEN telegram_chat_id"
            " ELSE signal_group_id END AS src_chat,"
            " CASE origin WHEN 'telegram' THEN telegram_message_id"
            " ELSE signal_timestamp END AS src_message,"
            " CASE origin WHEN 'telegram' THEN NULL"
            " ELSE signal_author END AS src_author,"
            " MAX(expire_attempts), MIN(expires_at) AS due, MIN(id) AS first_id"
            " FROM message_map WHERE expires_at IS NOT NULL AND expires_at <= ?"
            " GROUP BY pair, origin, src_chat, src_message, src_author"
            " ORDER BY due, first_id LIMIT ?",
            (cutoff, limit),
        )
        result = []
        for pair, origin, chat_id, message_id, author, attempts, _, _ in sources:
            origin = Platform(origin)
            source = MessageRef(origin, chat_id, message_id, author)
            condition, params = self._source_condition(source)
            if origin is Platform.TELEGRAM:
                columns = "signal_group_id, signal_timestamp, signal_author"
            else:
                columns = "telegram_chat_id, telegram_message_id, NULL"
            rows = await self._fetchall(
                f"SELECT {columns} FROM message_map WHERE pair = ? AND {condition}"
                " AND expires_at IS NOT NULL ORDER BY id, send_order",
                (pair, *params),
            )
            targets = tuple(
                MessageRef(origin.other, chat, message, target_author)
                for chat, message, target_author in rows
            )
            result.append(Expiration(pair, origin, source, targets, int(attempts)))
        return result

    async def finish_expiration(self, pair: str, source: MessageRef) -> None:
        """Mark the expiry of `source` as done; the mapping rows stay.

        The rows then expire through the normal retention period. Unknown
        sources are a no-op.
        """
        condition, params = self._source_condition(source)
        async with self.transaction() as db:
            await db.execute(
                "UPDATE message_map SET expires_at = NULL"
                f" WHERE pair = ? AND {condition}",
                (pair, *params),
            )

    async def fail_expiration(
        self, pair: str, source: MessageRef, *, max_attempts: int = 5
    ) -> bool:
        """Count a failed deletion attempt for the expiry of `source`.

        Returns True if it will be retried, False if `max_attempts` was
        reached (the expiry is then given up) or nothing is pending.
        """
        if max_attempts < 1:
            raise ValueError("max_attempts must be at least 1")
        condition, params = self._source_condition(source)
        where = f"pair = ? AND {condition} AND expires_at IS NOT NULL"
        async with self.transaction() as db:
            await db.execute(
                "UPDATE message_map SET expire_attempts = expire_attempts + 1"
                f" WHERE {where}",
                (pair, *params),
            )
            async with db.execute(
                f"SELECT MAX(expire_attempts) FROM message_map WHERE {where}",
                (pair, *params),
            ) as cursor:
                row = await cursor.fetchone()
            attempts = None if row is None else row[0]
            if attempts is None:
                return False
            if attempts < max_attempts:
                return True
            await db.execute(
                f"UPDATE message_map SET expires_at = NULL WHERE {where}",
                (pair, *params),
            )
        # No full ref here: Signal authors can be phone numbers
        log.warning(
            "Giving up deleting the expired copies of %s message %s in pair %s"
            " after %d attempts",
            source.platform,
            source.message_id,
            pair,
            attempts,
        )
        return False

    ### Emulated reactions

    async def add_emulated_reaction(
        self,
        pair: str,
        target: MessageRef,
        sender_id: str,
        emoji: str,
        emulated: MessageRef,
    ) -> None:
        """Record that `emulated` emulates a reaction of `sender_id` on `target`.

        Raises `ValueError` if `emulated` is a Signal ref without author.
        """
        if emulated.platform is Platform.SIGNAL and emulated.author is None:
            raise ValueError(f"emulated Signal message {emulated} has no author")
        async with self.transaction() as db:
            await db.execute(
                "INSERT INTO emulated_reactions (pair, target_platform,"
                " target_chat_id, target_message_id, target_author, sender_id,"
                " emoji, emulated_platform, emulated_chat_id, emulated_message_id,"
                " emulated_author, created_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    pair,
                    target.platform.value,
                    target.chat_id,
                    target.message_id,
                    target.author,
                    sender_id,
                    emoji,
                    emulated.platform.value,
                    emulated.chat_id,
                    emulated.message_id,
                    emulated.author,
                    _timestamp(),
                ),
            )

    def _emulated_query(
        self,
        pair: str,
        target: MessageRef,
        sender_id: str,
        emoji: str,
        strict: bool,
    ) -> tuple[str, tuple] | None:
        """Return the query selecting the latest matching emulated reaction.

        Returns None if nothing can match (strict lookup without author).
        """
        match = self._match(target, "target", strict)
        if match is None:
            return None
        condition, params = match
        return (
            "SELECT id, emulated_platform, emulated_chat_id,"
            " emulated_message_id, emulated_author FROM emulated_reactions"
            f" WHERE pair = ? AND target_platform = ? AND {condition}"
            " AND sender_id = ? AND emoji = ?"
            " ORDER BY id DESC LIMIT 1",
            (pair, target.platform.value, *params, sender_id, emoji),
        )

    async def find_emulated_reaction(
        self,
        pair: str,
        target: MessageRef,
        sender_id: str,
        emoji: str,
        *,
        strict: bool = False,
    ) -> MessageRef | None:
        """Return the latest matching emulated reaction message; keeps it.

        Non-destructive version of `pop_emulated_reaction()`, with the same
        matching rules.
        """
        query = self._emulated_query(pair, target, sender_id, emoji, strict)
        if query is None:
            return None
        row = await self._fetchone(*query)
        if row is None:
            return None
        _, platform, chat_id, message_id, author = row
        return MessageRef(Platform(platform), chat_id, message_id, author)

    async def pop_emulated_reaction(
        self,
        pair: str,
        target: MessageRef,
        sender_id: str,
        emoji: str,
        *,
        strict: bool = False,
    ) -> MessageRef | None:
        """Remove and return the latest matching emulated reaction message.

        `target` is matched like in `find_counterparts()`, incl. `strict`.
        """
        query = self._emulated_query(pair, target, sender_id, emoji, strict)
        if query is None:
            return None
        async with self.transaction() as db:
            async with db.execute(*query) as cursor:
                row = await cursor.fetchone()
            if row is None:
                return None
            row_id, platform, chat_id, message_id, author = row
            await db.execute("DELETE FROM emulated_reactions WHERE id = ?", (row_id,))
        return MessageRef(Platform(platform), chat_id, message_id, author)

    ### Users

    async def upsert_user(self, sender: Sender) -> None:
        """Insert or update a known user and refresh its last seen time."""
        async with self.transaction() as db:
            await db.execute(
                "INSERT INTO users (platform, user_id, display_name, username,"
                " last_seen) VALUES (?, ?, ?, ?, ?)"
                " ON CONFLICT (platform, user_id) DO UPDATE SET"
                " display_name = excluded.display_name,"
                " username = excluded.username, last_seen = excluded.last_seen",
                (
                    sender.platform.value,
                    sender.user_id,
                    sender.display_name,
                    sender.username,
                    _timestamp(),
                ),
            )

    @staticmethod
    def _sender(row: tuple) -> Sender:
        """Return a `Sender` for a (platform, user_id, name, username) row."""
        platform, user_id, display_name, username = row
        return Sender(Platform(platform), user_id, display_name, username)

    async def get_user(self, platform: Platform, user_id: str) -> Sender | None:
        """Return the known user, if any."""
        row = await self._fetchone(
            "SELECT platform, user_id, display_name, username FROM users"
            " WHERE platform = ? AND user_id = ?",
            (platform.value, user_id),
        )
        return None if row is None else self._sender(row)

    async def list_users(self, platform: Platform | None = None) -> list[Sender]:
        """Return all known users, optionally only those on `platform`."""
        value = None if platform is None else platform.value
        rows = await self._fetchall(
            "SELECT platform, user_id, display_name, username FROM users"
            " WHERE ? IS NULL OR platform = ?"
            " ORDER BY platform, display_name, user_id",
            (value, value),
        )
        return [self._sender(row) for row in rows]

    async def link_users(self, telegram_user_id: str, signal_user_id: str) -> None:
        """Link a Telegram and a Signal user, replacing earlier links of both.

        Users which are not known yet get a placeholder entry using their
        ID as display name.
        """
        now = _timestamp()
        async with self.transaction() as db:
            await db.executemany(
                "INSERT OR IGNORE INTO users (platform, user_id, display_name,"
                " username, last_seen) VALUES (?, ?, ?, NULL, ?)",
                [
                    (Platform.TELEGRAM.value, telegram_user_id, telegram_user_id, now),
                    (Platform.SIGNAL.value, signal_user_id, signal_user_id, now),
                ],
            )
            await db.execute(
                "DELETE FROM user_links WHERE telegram_user_id = ?"
                " OR signal_user_id = ?",
                (telegram_user_id, signal_user_id),
            )
            await db.execute(
                "INSERT INTO user_links (telegram_user_id, signal_user_id,"
                " created_at) VALUES (?, ?, ?)",
                (telegram_user_id, signal_user_id, now),
            )

    async def unlink_users(
        self,
        telegram_user_id: str | None = None,
        signal_user_id: str | None = None,
    ) -> int:
        """Remove links of the given user(s); return the number removed."""
        if telegram_user_id is None and signal_user_id is None:
            raise ValueError("pass telegram_user_id and/or signal_user_id")
        async with self.transaction() as db:
            cursor = await db.execute(
                "DELETE FROM user_links WHERE telegram_user_id = ?"
                " OR signal_user_id = ?",
                (telegram_user_id, signal_user_id),
            )
            return cursor.rowcount

    async def linked_user(self, platform: Platform, user_id: str) -> Sender | None:
        """Return the linked user on the other platform, if any."""
        if platform is Platform.TELEGRAM:
            own, other = "telegram_user_id", "signal_user_id"
        else:
            own, other = "signal_user_id", "telegram_user_id"
        row = await self._fetchone(
            "SELECT u.platform, u.user_id, u.display_name, u.username"
            " FROM user_links l JOIN users u"
            f" ON u.platform = ? AND u.user_id = l.{other}"
            f" WHERE l.{own} = ?",
            (platform.other.value, user_id),
        )
        return None if row is None else self._sender(row)

    async def list_links(self) -> list[tuple[Sender, Sender]]:
        """Return all (Telegram user, Signal user) links."""
        rows = await self._fetchall(
            "SELECT t.platform, t.user_id, t.display_name, t.username,"
            " s.platform, s.user_id, s.display_name, s.username"
            " FROM user_links l"
            " JOIN users t ON t.platform = l.telegram_platform"
            " AND t.user_id = l.telegram_user_id"
            " JOIN users s ON s.platform = l.signal_platform"
            " AND s.user_id = l.signal_user_id"
            " ORDER BY t.display_name, t.user_id"
        )
        return [(self._sender(row[:4]), self._sender(row[4:])) for row in rows]

    ### Maintenance

    async def migrate_chat(self, old_chat_id: str, new_chat_id: str) -> int:
        """Handle a Telegram group migration; a no-op which returns 0.

        A supergroup has its own message ID sequence, so rewriting old rows
        to the new chat ID would make new messages collide with old ones
        (false echoes, wrong deletes). Old rows stay under the old chat ID
        and expire through the retention period.
        """
        log.debug(
            "Chat %s migrated to %s; old store rows are kept", old_chat_id, new_chat_id
        )
        return 0

    async def purge_expired(
        self, retention_days: int, *, now: datetime | None = None
    ) -> int:
        """Delete entries older than `retention_days`; return rows deleted.

        Purges message map entries (except those with a pending expiry),
        emulated reactions, processed event IDs
        and users which are not linked and were not seen within the period.
        `retention_days` must be within 2..3650. `now` defaults to the
        current time. Errors are not caught here; the caller logs them.
        """
        if not 2 <= retention_days <= 3650:
            raise ValueError(f"retention_days must be 2..3650, not {retention_days}")
        if now is None:
            now = datetime.now(UTC)
        cutoff = _timestamp(now - timedelta(days=retention_days))
        deleted = 0
        async with self.transaction() as db:
            for sql in (
                # Rows with a pending expiry are kept until it is done
                "DELETE FROM message_map WHERE created_at < ? AND expires_at IS NULL",
                "DELETE FROM emulated_reactions WHERE created_at < ?",
                "DELETE FROM processed_events WHERE processed_at < ?",
                (
                    "DELETE FROM users WHERE last_seen < ? AND NOT EXISTS ("
                    "SELECT 1 FROM user_links l WHERE"
                    " (l.telegram_platform = users.platform"
                    " AND l.telegram_user_id = users.user_id)"
                    " OR (l.signal_platform = users.platform"
                    " AND l.signal_user_id = users.user_id))"
                ),
            ):
                cursor = await db.execute(sql, (cutoff,))
                deleted += cursor.rowcount
        if deleted:
            log.info("Purged %d expired store rows", deleted)
        return deleted

    async def stats(self) -> dict[str, int]:
        """Return the number of rows per table."""
        result = {}
        for table in sorted(DATA_TABLES):
            # Table names come from a fixed internal set, not from input
            row = await self._fetchone(f"SELECT COUNT(*) FROM {table}")
            result[table] = int(row[0])
        return result
