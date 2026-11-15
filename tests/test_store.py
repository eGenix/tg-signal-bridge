"""Tests for the SQLite store."""

import asyncio
import os
import stat
from datetime import UTC, datetime, timedelta

import aiosqlite
import pytest

from tg_signal_bridge.model import MessageRef, Platform, Sender
from tg_signal_bridge.store import (
    COMPAT_VERSION,
    SCHEMA_VERSION,
    V1_PLATFORMS,
    Expiration,
    Store,
    StoreError,
)

TG = Platform.TELEGRAM
SIG = Platform.SIGNAL


def tg(message_id: str, chat_id: str = "-100") -> MessageRef:
    """Return a Telegram `MessageRef`."""
    return MessageRef(TG, chat_id, message_id)


def sig(ts: str, author: str | None = "+491", group: str = "G1") -> MessageRef:
    """Return a Signal `MessageRef`."""
    return MessageRef(SIG, group, ts, author)


@pytest.fixture
async def store(tmp_path):
    """Return an opened store in a temporary directory."""
    async with Store(tmp_path / "db" / "bridge.sqlite3") as store:
        yield store


### Setup


async def test_open_sets_pragmas_and_version(tmp_path):
    """The store uses WAL, foreign keys and the current schema version."""
    path = tmp_path / "bridge.sqlite3"
    async with Store(path):
        pass
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    async with aiosqlite.connect(path) as db:
        async with db.execute("PRAGMA journal_mode") as cur:
            assert (await cur.fetchone())[0] == "wal"
        async with db.execute("PRAGMA user_version") as cur:
            assert (await cur.fetchone())[0] == SCHEMA_VERSION
    # Reopening an existing database works
    async with Store(path) as store, store.db.execute("PRAGMA foreign_keys") as cur:
        assert (await cur.fetchone())[0] == 1


async def test_open_tightens_permissions(tmp_path):
    """Existing database, WAL and SHM files get mode 0600."""
    path = tmp_path / "bridge.sqlite3"
    async with Store(path) as store:
        await store.claim_event("e1")
        for suffix in ("", "-wal", "-shm"):
            file = path.with_name(path.name + suffix)
            if file.exists():
                os.chmod(file, 0o644)
    os.chmod(path, 0o644)
    async with Store(path):
        for suffix in ("", "-wal", "-shm"):
            file = path.with_name(path.name + suffix)
            if file.exists():
                assert stat.S_IMODE(file.stat().st_mode) == 0o600, suffix


async def set_db_versions(path, user_version: int, compat: int | None) -> None:
    """Set the schema version and compat version of an existing database."""
    async with aiosqlite.connect(path) as db:
        await db.execute(f"PRAGMA user_version = {int(user_version)}")
        if compat is not None:
            await db.execute(
                "UPDATE meta SET value = ? WHERE key = 'compat_version'",
                (str(compat),),
            )
        await db.commit()


async def test_compat_version_recorded(tmp_path):
    """The compat version is stored in the meta table."""
    path = tmp_path / "bridge.sqlite3"
    async with Store(path) as store:
        async with store.db.execute(
            "SELECT value FROM meta WHERE key = 'compat_version'"
        ) as cur:
            assert int((await cur.fetchone())[0]) == COMPAT_VERSION
    assert 1 <= COMPAT_VERSION <= SCHEMA_VERSION


async def test_newer_compatible_schema_accepted(tmp_path):
    """A newer database stays usable if its compat version allows it."""
    path = tmp_path / "bridge.sqlite3"
    async with Store(path):
        pass
    await set_db_versions(path, SCHEMA_VERSION + 1, SCHEMA_VERSION)
    async with Store(path) as store:
        assert await store.claim_event("e1")
    # The newer version is left untouched
    async with aiosqlite.connect(path) as db:
        async with db.execute("PRAGMA user_version") as cur:
            assert (await cur.fetchone())[0] == SCHEMA_VERSION + 1


async def test_newer_incompatible_schema_rejected(tmp_path):
    """A newer database with a higher compat version is refused."""
    path = tmp_path / "bridge.sqlite3"
    async with Store(path):
        pass
    await set_db_versions(path, SCHEMA_VERSION + 1, SCHEMA_VERSION + 1)
    with pytest.raises(StoreError, match="newer"):
        await Store(path).open()


async def test_newer_schema_rejected(tmp_path):
    """A newer database without compat information is not touched."""
    path = tmp_path / "bridge.sqlite3"
    async with aiosqlite.connect(path) as db:
        await db.execute(f"PRAGMA user_version = {SCHEMA_VERSION + 1}")
        await db.commit()
    store = Store(path)
    with pytest.raises(StoreError, match="newer"):
        await store.open()


async def test_not_open():
    """Using a store before `open()` fails."""
    with pytest.raises(StoreError, match="not open"):
        await Store("unused.sqlite3").claim_event("x")


def test_frozen_platform_values():
    """The frozen constraint values match the `Platform` enum."""
    assert set(V1_PLATFORMS) == {p.value for p in Platform}


async def test_platform_check_constraint(store):
    """The database rejects unknown platform values."""
    with pytest.raises(aiosqlite.IntegrityError):
        await store.db.execute(
            "INSERT INTO users (platform, user_id, display_name, last_seen)"
            " VALUES ('matrix', '1', 'x', '2026')"
        )


### Processed events


async def test_claim_event(store):
    """An event can only be claimed once."""
    assert await store.claim_event("telegram:update:1") is True
    assert await store.claim_event("telegram:update:1") is False
    assert await store.claim_event("telegram:update:2") is True


async def test_claim_event_survives_restart(tmp_path):
    """Claimed events stay claimed after reopening the store."""
    path = tmp_path / "bridge.sqlite3"
    async with Store(path) as store:
        assert await store.claim_event("e1")
    async with Store(path) as store:
        assert not await store.claim_event("e1")


async def test_is_processed(store):
    """`is_processed` only checks and never records anything."""
    assert await store.is_processed("e1") is False
    assert await store.is_processed("e1") is False
    assert (await store.stats())["processed_events"] == 0
    assert await store.claim_event("e1") is True
    assert await store.is_processed("e1") is True
    await store.unclaim_event("e1")
    assert await store.is_processed("e1") is False


async def test_unclaim_event(store):
    """An unclaimed event can be claimed again; unknown IDs are a no-op."""
    assert await store.claim_event("e1")
    await store.unclaim_event("e1")
    assert await store.claim_event("e1")
    await store.unclaim_event("never-claimed")


### Message map


async def test_mapping_telegram_origin(store):
    """A Telegram message maps to all Signal messages and back."""
    await store.add_mapping("p", TG, tg("1"), [sig("1000"), sig("1001")])
    assert await store.find_counterparts("p", tg("1")) == [sig("1000"), sig("1001")]
    assert await store.find_counterparts("p", sig("1001")) == [tg("1")]
    # Author is optional for non-strict lookups
    assert await store.find_counterparts("p", sig("1000", None)) == [tg("1")]
    assert await store.find_counterparts("p", sig("1000", None), strict=True) == []
    assert await store.find_counterparts("p", sig("1000"), strict=True) == [tg("1")]
    # Wrong author, pair or chat do not match
    assert await store.find_counterparts("p", sig("1000", "+499")) == []
    assert await store.find_counterparts("q", tg("1")) == []
    assert await store.find_counterparts("p", tg("1", "-200")) == []


async def test_mapping_signal_origin_keeps_order(store):
    """Counterparts come back in send order."""
    targets = [tg("12"), tg("10"), tg("11")]
    await store.add_mapping("p", SIG, sig("5"), targets)
    assert await store.find_counterparts("p", sig("5")) == targets
    assert await store.find_counterparts("p", tg("10")) == [sig("5")]


async def test_mapping_signal_source_without_author(store):
    """Signal sources without author only match author-less lookups."""
    await store.add_mapping("p", SIG, sig("7", None), [tg("1")])
    assert await store.find_counterparts("p", tg("1")) == [sig("7", None)]
    assert await store.find_counterparts("p", sig("7", None)) == [tg("1")]
    # A given author does not match a stored NULL author
    assert await store.find_counterparts("p", sig("7")) == []
    assert await store.find_counterparts("p", sig("7", None), strict=True) == []


async def test_mapping_signal_target_requires_author(store):
    """Signal refs sent by the bridge always need an author."""
    with pytest.raises(ValueError, match="author"):
        await store.add_mapping("p", TG, tg("1"), [sig("7", None)])
    with pytest.raises(ValueError, match="author"):
        await store.add_emulated_reaction("p", sig("5"), "u", "x", sig("6", None))


async def test_mapping_timestamp_collision(store):
    """Two Signal authors with the same timestamp are kept apart."""
    await store.add_mapping("p", TG, tg("1"), [sig("1000", "+491")])
    await store.add_mapping("p", TG, tg("2"), [sig("1000", "+492")])
    assert await store.find_counterparts("p", sig("1000", "+491")) == [tg("1")]
    assert await store.find_counterparts("p", sig("1000", "+492")) == [tg("2")]
    assert await store.find_counterparts("p", sig("1000", "+493")) == []
    assert await store.find_counterparts("p", sig("1000", None)) == [tg("1"), tg("2")]
    assert await store.find_counterparts("p", sig("1000", None), strict=True) == []
    assert await store.is_bridge_message(sig("1000", "+492")) is True
    assert await store.is_bridge_message(sig("1000", "+493")) is False
    assert await store.is_bridge_message(sig("1000", None)) is False


async def test_mapping_records_event(store):
    """`event_id` is recorded as processed together with the mapping."""
    await store.add_mapping("p", TG, tg("1"), [sig("1000")], event_id="e1")
    assert await store.is_processed("e1") is True
    assert await store.find_counterparts("p", tg("1")) == [sig("1000")]
    # An already processed event ID does not prevent the mapping
    await store.add_mapping("p", TG, tg("2"), [sig("1001")], event_id="e1")
    assert await store.find_counterparts("p", tg("2")) == [sig("1001")]
    # Without event_id nothing gets recorded
    await store.add_mapping("p", TG, tg("3"), [sig("1002")])
    assert (await store.stats())["processed_events"] == 1


async def test_mapping_event_is_atomic(store, monkeypatch):
    """If the mapping cannot be written, the event is not recorded either."""

    async def failing_executemany(*args, **kwargs):
        """Fail like a database error while writing the mapping rows."""
        raise aiosqlite.OperationalError("disk I/O error")

    monkeypatch.setattr(store.db, "executemany", failing_executemany)
    with pytest.raises(aiosqlite.OperationalError):
        await store.add_mapping("p", TG, tg("1"), [sig("1000")], event_id="e1")
    monkeypatch.undo()
    assert not store.db.in_transaction
    assert await store.is_processed("e1") is False
    assert await store.find_counterparts("p", tg("1")) == []


async def test_mapping_is_idempotent(store):
    """Adding the same mapping twice stores it only once."""
    await store.add_mapping("p", TG, tg("1"), [sig("1000"), sig("1001")])
    await store.add_mapping("p", TG, tg("1"), [sig("1000"), sig("1001")])
    assert (await store.stats())["message_map"] == 2
    assert await store.find_counterparts("p", tg("1")) == [sig("1000"), sig("1001")]
    await store.add_mapping("p", SIG, sig("5", None), [tg("9")])
    await store.add_mapping("p", SIG, sig("5", None), [tg("9")])
    assert (await store.stats())["message_map"] == 3


async def test_mapping_platform_mismatch(store):
    """Refs on the wrong platform are rejected."""
    with pytest.raises(ValueError):
        await store.add_mapping("p", TG, sig("1"), [sig("2")])
    with pytest.raises(ValueError):
        await store.add_mapping("p", TG, tg("1"), [tg("2")])
    with pytest.raises(ValueError, match="no target"):
        await store.add_mapping("p", TG, tg("1"), [])
    assert (await store.stats())["message_map"] == 0


async def test_is_bridge_message(store):
    """Only messages sent by the bridge count as bridge messages."""
    await store.add_mapping("p", TG, tg("1"), [sig("1000")])
    assert await store.is_bridge_message(sig("1000")) is True
    # Always strict: Signal refs without author never match
    assert await store.is_bridge_message(sig("1000", None)) is False
    assert await store.is_bridge_message(tg("1")) is False
    assert await store.is_bridge_message(sig("9")) is False
    await store.add_emulated_reaction("p", tg("1"), "u1", "🦄", tg("2"))
    assert await store.is_bridge_message(tg("2")) is True


### Disappearing messages (expirations)

T0 = datetime(2026, 11, 15, 12, 0, tzinfo=UTC)


async def test_expiration_naive_datetime_rejected(store):
    """Expiry times have to be timezone aware."""
    with pytest.raises(ValueError, match="naive"):
        await store.add_mapping(
            "p", SIG, sig("5"), [tg("10")], expires_at=datetime(2026, 1, 1)
        )
    assert (await store.stats())["message_map"] == 0
    with pytest.raises(ValueError, match="naive"):
        await store.due_expirations(datetime(2026, 1, 1))


async def test_due_expirations(store):
    """Due mappings are returned with their targets in send order."""
    await store.add_mapping(
        "p", SIG, sig("5"), [tg("11"), tg("10")], event_id="e5", expires_at=T0
    )
    await store.add_mapping(
        "p",
        TG,
        tg("1"),
        [sig("1000", "+49b")],
        expires_at=T0 + timedelta(hours=1),
    )
    await store.add_mapping("p", TG, tg("2"), [sig("1001", "+49b")])
    assert await store.due_expirations(T0 - timedelta(seconds=1)) == []
    first = Expiration("p", SIG, sig("5"), (tg("11"), tg("10")), 0)
    assert await store.due_expirations(T0) == [first]
    second = Expiration("p", TG, tg("1"), (sig("1000", "+49b"),), 0)
    later = T0 + timedelta(hours=2)
    assert await store.due_expirations(later) == [first, second]
    assert await store.due_expirations(later, limit=1) == [first]
    with pytest.raises(ValueError):
        await store.due_expirations(later, limit=0)
    # The default for `now` is the current time
    assert await store.due_expirations() == [first, second]


async def test_finish_expiration_keeps_mapping(store):
    """Finished expirations are not returned again; the mapping stays."""
    await store.add_mapping("p", SIG, sig("5"), [tg("10")], expires_at=T0)
    await store.finish_expiration("p", sig("5"))
    assert await store.due_expirations(T0) == []
    assert await store.find_counterparts("p", sig("5")) == [tg("10")]
    assert await store.find_counterparts("p", tg("10")) == [sig("5")]
    # Unknown sources are a no-op
    await store.finish_expiration("p", sig("99"))


async def test_fail_expiration(store):
    """Failed expirations are retried until max_attempts is reached."""
    await store.add_mapping("p", SIG, sig("5"), [tg("10"), tg("11")], expires_at=T0)
    assert await store.fail_expiration("p", sig("5"), max_attempts=3) is True
    (expiration,) = await store.due_expirations(T0)
    assert expiration.attempts == 1
    assert await store.fail_expiration("p", sig("5"), max_attempts=3) is True
    assert await store.fail_expiration("p", sig("5"), max_attempts=3) is False
    assert await store.due_expirations(T0) == []
    assert await store.find_counterparts("p", sig("5")) == [tg("10"), tg("11")]
    # Nothing pending: nothing to retry
    assert await store.fail_expiration("p", sig("5")) is False
    assert await store.fail_expiration("p", sig("99")) is False
    with pytest.raises(ValueError):
        await store.fail_expiration("p", sig("5"), max_attempts=0)


async def test_expiration_matches_exact_source(store):
    """Timestamp collisions between Signal authors are kept apart."""
    await store.add_mapping("p", SIG, sig("5", "+491"), [tg("10")], expires_at=T0)
    await store.add_mapping("p", SIG, sig("5", "+492"), [tg("20")])
    await store.add_mapping("q", SIG, sig("5", "+491"), [tg("30")], expires_at=T0)
    assert await store.due_expirations(T0) == [
        Expiration("p", SIG, sig("5", "+491"), (tg("10"),), 0),
        Expiration("q", SIG, sig("5", "+491"), (tg("30"),), 0),
    ]
    await store.finish_expiration("p", sig("5", "+492"))
    await store.finish_expiration("p", sig("5", "+491"))
    assert await store.due_expirations(T0) == [
        Expiration("q", SIG, sig("5", "+491"), (tg("30"),), 0)
    ]


async def test_purge_skips_pending_expiry(store):
    """A pending expiry outlives retention until it is finished."""
    now = datetime.now(UTC)
    in_28_days = now + timedelta(days=28)
    after_3_days = now + timedelta(days=3)
    await store.add_mapping("p", SIG, sig("5"), [tg("10")], expires_at=in_28_days)
    await store.add_mapping("p", TG, tg("1"), [sig("1000")])
    # Only the mapping without pending expiry is purged
    assert await store.purge_expired(2, now=after_3_days) == 1
    assert await store.find_counterparts("p", sig("5")) == [tg("10")]
    assert await store.due_expirations(after_3_days) == []
    assert await store.due_expirations(in_28_days) == [
        Expiration("p", SIG, sig("5"), (tg("10"),), 0)
    ]
    await store.finish_expiration("p", sig("5"))
    assert await store.purge_expired(2, now=after_3_days) == 1
    assert await store.find_counterparts("p", sig("5")) == []


async def test_purge_after_expiry_given_up(store):
    """Once retries are given up, the mapping is purgeable again."""
    now = datetime.now(UTC)
    await store.add_mapping(
        "p", SIG, sig("5"), [tg("10")], expires_at=now + timedelta(days=28)
    )
    after_3_days = now + timedelta(days=3)
    assert await store.fail_expiration("p", sig("5"), max_attempts=2) is True
    assert await store.purge_expired(2, now=after_3_days) == 0
    assert await store.fail_expiration("p", sig("5"), max_attempts=2) is False
    assert await store.purge_expired(2, now=after_3_days) == 1


async def test_due_after_downtime(store):
    """Expiries which passed while the bridge was down are due at once."""
    long_ago = datetime.now(UTC) - timedelta(days=10)
    await store.add_mapping("p", SIG, sig("5"), [tg("10")], expires_at=long_ago)
    await store.add_mapping(
        "p", SIG, sig("6"), [tg("11")], expires_at=long_ago + timedelta(days=5)
    )
    assert await store.due_expirations() == [
        Expiration("p", SIG, sig("5"), (tg("10"),), 0),
        Expiration("p", SIG, sig("6"), (tg("11"),), 0),
    ]


### Emulated reactions


async def test_emulated_reactions(store):
    """Emulated reactions can be stored and popped once."""
    await store.add_emulated_reaction("p", sig("5"), "u1", "🦄", sig("6", "+49b"))
    await store.add_emulated_reaction("p", sig("5"), "u2", "🦄", sig("7", "+49b"))
    assert await store.pop_emulated_reaction("p", sig("5"), "u1", "👍") is None
    assert await store.pop_emulated_reaction("q", sig("5"), "u1", "🦄") is None
    popped = await store.pop_emulated_reaction("p", sig("5", None), "u1", "🦄")
    assert popped == sig("6", "+49b")
    assert await store.pop_emulated_reaction("p", sig("5"), "u1", "🦄") is None
    assert await store.pop_emulated_reaction("p", sig("5"), "u2", "🦄") == sig(
        "7", "+49b"
    )


async def test_find_emulated_reaction(store):
    """`find_emulated_reaction` matches like pop, but keeps the entry."""
    await store.add_emulated_reaction("p", sig("5"), "u1", "x", sig("6", "+49b"))
    await store.add_emulated_reaction("p", sig("5"), "u1", "x", sig("7", "+49b"))
    # The latest match wins, and finding it twice returns the same entry
    assert await store.find_emulated_reaction("p", sig("5"), "u1", "x") == sig(
        "7", "+49b"
    )
    assert await store.find_emulated_reaction("p", sig("5"), "u1", "x") == sig(
        "7", "+49b"
    )
    assert (await store.stats())["emulated_reactions"] == 2
    assert await store.find_emulated_reaction("p", sig("5"), "u1", "y") is None
    assert await store.find_emulated_reaction("q", sig("5"), "u1", "x") is None
    assert await store.find_emulated_reaction("p", sig("5", "+499"), "u1", "x") is None
    # Same strict rule as pop_emulated_reaction
    target = sig("5", None)
    assert await store.find_emulated_reaction("p", target, "u1", "x") == sig(
        "7", "+49b"
    )
    found = await store.find_emulated_reaction("p", target, "u1", "x", strict=True)
    assert found is None
    popped = await store.pop_emulated_reaction("p", sig("5"), "u1", "x")
    assert popped == sig("7", "+49b")
    assert await store.find_emulated_reaction("p", sig("5"), "u1", "x") == sig(
        "6", "+49b"
    )


async def test_emulated_reactions_strict(store):
    """Strict matching needs the exact target author."""
    await store.add_emulated_reaction("p", sig("5"), "u1", "x", sig("6", "+49b"))
    target = sig("5", None)
    assert (
        await store.pop_emulated_reaction("p", target, "u1", "x", strict=True) is None
    )
    other = sig("5", "+499")
    assert await store.pop_emulated_reaction("p", other, "u1", "x") is None
    popped = await store.pop_emulated_reaction("p", sig("5"), "u1", "x", strict=True)
    assert popped == sig("6", "+49b")


### Users


async def test_users(store):
    """Users are inserted, updated and listed."""
    alice = Sender(TG, "11", "Alice", "alice")
    bob = Sender(SIG, "uuid-b", "Bob", "+492")
    await store.upsert_user(alice)
    await store.upsert_user(bob)
    assert await store.get_user(TG, "11") == alice
    await store.upsert_user(Sender(TG, "11", "Alice B", None))
    assert await store.get_user(TG, "11") == Sender(TG, "11", "Alice B", None)
    assert await store.get_user(SIG, "11") is None
    assert await store.list_users() == [bob, Sender(TG, "11", "Alice B", None)]
    assert await store.list_users(SIG) == [bob]


async def test_user_links(store):
    """Users can be linked 1:1 and unlinked."""
    alice = Sender(TG, "11", "Alice", "alice")
    await store.upsert_user(alice)
    await store.link_users("11", "uuid-b")
    # Unknown users get a placeholder entry
    bob = Sender(SIG, "uuid-b", "uuid-b", None)
    assert await store.linked_user(TG, "11") == bob
    assert await store.linked_user(SIG, "uuid-b") == alice
    assert await store.linked_user(TG, "12") is None
    assert await store.list_links() == [(alice, bob)]
    # Relinking replaces the earlier link on both sides
    await store.link_users("11", "uuid-c")
    assert await store.linked_user(SIG, "uuid-b") is None
    await store.link_users("13", "uuid-c")
    assert await store.linked_user(TG, "11") is None
    assert len(await store.list_links()) == 1
    assert await store.unlink_users(signal_user_id="uuid-c") == 1
    assert await store.list_links() == []
    await store.link_users("11", "uuid-b")
    assert await store.unlink_users(telegram_user_id="11") == 1
    assert await store.unlink_users(telegram_user_id="11") == 0
    with pytest.raises(ValueError):
        await store.unlink_users()


### Maintenance


async def test_migrate_chat_keeps_old_rows(store):
    """Chat migrations leave old rows under the old chat ID (no-op).

    A supergroup has its own message ID sequence, so rewriting old rows
    would make new messages collide with old ones.
    """
    await store.add_mapping("p", SIG, sig("1000"), [tg("42", "-5")])
    await store.add_emulated_reaction("p", tg("1", "-5"), "u", "x", tg("2", "-5"))
    assert await store.migrate_chat("-5", "-1005") == 0
    assert await store.find_counterparts("p", sig("1000")) == [tg("42", "-5")]
    assert await store.is_bridge_message(tg("42", "-5")) is True
    # Message 42 in the new supergroup is a different message
    assert await store.is_bridge_message(tg("42", "-1005")) is False
    assert await store.find_counterparts("p", tg("42", "-1005")) == []
    assert await store.pop_emulated_reaction("p", tg("1", "-1005"), "u", "x") is None
    assert await store.pop_emulated_reaction("p", tg("1", "-5"), "u", "x") == tg(
        "2", "-5"
    )


async def test_purge_expired(store):
    """Old entries are purged, recent and linked ones are kept."""
    await store.claim_event("e1")
    await store.add_mapping("p", TG, tg("1"), [sig("1000")])
    await store.add_emulated_reaction("p", tg("1"), "u", "x", tg("2"))
    await store.upsert_user(Sender(TG, "11", "Alice"))
    await store.link_users("12", "uuid-b")
    assert await store.purge_expired(30) == 0
    later = datetime.now(UTC) + timedelta(days=31)
    # processed event, mapping, emulated reaction and unlinked user Alice
    assert await store.purge_expired(30, now=later) == 4
    stats = await store.stats()
    assert stats == {
        "processed_events": 0,
        "message_map": 0,
        "emulated_reactions": 0,
        "users": 2,
        "user_links": 1,
    }
    assert await store.find_counterparts("p", tg("1")) == []
    assert await store.get_user(TG, "11") is None
    assert len(await store.list_links()) == 1


async def test_upsert_refreshes_last_seen(store):
    """Seeing a user again protects it from the purge."""
    await store.upsert_user(Sender(TG, "11", "Alice"))
    await store.db.execute("UPDATE users SET last_seen = '2000-01-01T00:00:00Z'")
    await store.upsert_user(Sender(TG, "11", "Alice"))
    assert await store.purge_expired(30) == 0
    assert await store.get_user(TG, "11") is not None


@pytest.mark.parametrize("days", [0, 1, 3651])
async def test_purge_retention_range(store, days):
    """The retention period has to be within 2..3650 days."""
    with pytest.raises(ValueError):
        await store.purge_expired(days)


async def test_transaction_rollback(store):
    """A failing write inside a transaction leaves no partial data."""
    with pytest.raises(aiosqlite.IntegrityError):
        async with store.transaction() as db:
            await db.execute(
                "INSERT INTO processed_events (event_id, processed_at)"
                " VALUES ('a', '2026')"
            )
            await db.execute(
                "INSERT INTO processed_events (event_id, processed_at)"
                " VALUES ('a', '2026')"
            )
    assert await store.claim_event("a") is True


class Gate:
    """Hold up one database call until released, to test cancellation."""

    reached: asyncio.Event
    release: asyncio.Event

    def __init__(self) -> None:
        """Create the gate events."""
        self.reached = asyncio.Event()
        self.release = asyncio.Event()

    def wrap(self, func):
        """Return `func` wrapped so that it waits for the gate first."""

        async def gated(*args, **kwargs):
            """Wait for the release, then call the real function."""
            self.reached.set()
            await self.release.wait()
            return await func(*args, **kwargs)

        return gated

    def wrap_begin(self, execute):
        """Return `execute` wrapped so that only BEGIN waits for the gate."""
        gated = self.wrap(execute)

        def maybe_gated(sql, *args, **kwargs):
            """Gate BEGIN statements, pass everything else through."""
            if sql.startswith("BEGIN"):
                return gated(sql, *args, **kwargs)
            return execute(sql, *args, **kwargs)

        return maybe_gated


async def cancel_at_gate(store, gate: Gate, event_id: str) -> None:
    """Cancel a `claim_event()` call while it waits at the gate."""
    task = asyncio.create_task(store.claim_event(event_id))
    await gate.reached.wait()
    task.cancel()
    await asyncio.sleep(0)
    # The call must not finish before the database operation is done
    assert not task.done()
    gate.release.set()
    with pytest.raises(asyncio.CancelledError):
        await task


async def test_cancel_during_begin(store, monkeypatch):
    """A cancel during BEGIN leaves no open transaction behind."""
    gate = Gate()
    monkeypatch.setattr(store.db, "execute", gate.wrap_begin(store.db.execute))
    await cancel_at_gate(store, gate, "e1")
    monkeypatch.undo()
    assert not store.db.in_transaction
    assert await store.claim_event("e1") is True
    assert await store.claim_event("e2") is True


async def test_cancel_during_commit(store, monkeypatch):
    """A cancel during COMMIT still commits and keeps the store usable."""
    gate = Gate()
    monkeypatch.setattr(store.db, "commit", gate.wrap(store.db.commit))
    await cancel_at_gate(store, gate, "e1")
    monkeypatch.undo()
    assert not store.db.in_transaction
    assert await store.claim_event("e1") is False
    assert await store.claim_event("e2") is True


async def test_cancel_inside_transaction_rolls_back(store):
    """A cancel inside the transaction body rolls back."""
    entered = asyncio.Event()

    async def writer():
        """Write a row, then wait forever inside the transaction."""
        async with store.transaction() as db:
            await db.execute(
                "INSERT INTO processed_events (event_id, processed_at)"
                " VALUES ('a', '2026')"
            )
            entered.set()
            await asyncio.Event().wait()

    task = asyncio.create_task(writer())
    await entered.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not store.db.in_transaction
    assert await store.claim_event("a") is True


### Read-only mode


async def test_readonly_open_reads_without_migrating(tmp_path):
    """A read-only store reads data but cannot write."""
    path = tmp_path / "db.sqlite3"
    async with Store(path) as store:
        await store.claim_event("e1")
    async with Store(path, readonly=True) as store:
        stats = await store.stats()
        assert stats["processed_events"] == 1
        with pytest.raises(aiosqlite.OperationalError, match="readonly"):
            await store.claim_event("e2")


async def test_readonly_missing_database(tmp_path):
    """A read-only store does not create a missing database."""
    path = tmp_path / "missing.sqlite3"
    with pytest.raises(StoreError, match="not found"):
        await Store(path, readonly=True).open()
    assert not path.exists()


async def test_readonly_refuses_outdated_schema(tmp_path):
    """A database needing migration is not migrated in read-only mode."""
    path = tmp_path / "old.sqlite3"
    async with aiosqlite.connect(path) as db:
        await db.execute("CREATE TABLE x (a)")
        await db.commit()
    with pytest.raises(StoreError, match="migrat"):
        await Store(path, readonly=True).open()
    async with aiosqlite.connect(path) as db:
        async with db.execute("PRAGMA user_version") as cursor:
            assert (await cursor.fetchone())[0] == 0
