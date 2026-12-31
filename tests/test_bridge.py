"""Tests for the bridge core router."""

import asyncio
import fcntl
import logging
import os
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fakes.fake_side import FakeSide

from tg_signal_bridge import bridge as bridge_mod
from tg_signal_bridge.bridge import Bridge
from tg_signal_bridge.config import (
    BridgeSettings,
    Config,
    ConfigFile,
    ForwardConfig,
    PairConfig,
    SignalSettings,
    TelegramSettings,
)
from tg_signal_bridge.logs import TRACE
from tg_signal_bridge.model import (
    Attachment,
    AttachmentKind,
    ChatMigrated,
    ChatMigratedError,
    DeleteMessage,
    EditMessage,
    HealthStatus,
    Mention,
    MessageRef,
    NewMessage,
    OutgoingMessage,
    PermanentError,
    Platform,
    Reaction,
    Sender,
    TransientError,
)
from tg_signal_bridge.store import Store

TG = Platform.TELEGRAM
SG = Platform.SIGNAL
TG_CHAT = "-1001234567890"
SG_GROUP = "Z3JvdXBpZA=="
ALICE = Sender(TG, "111", "Alice", "alice")
BOB = Sender(SG, "uuid-bob", "Bob", "+4900000001")

### Fixtures


def make_config(tmp_path: Path, **forward: bool) -> Config:
    """Build a config with a single pair "family"."""
    return Config(
        bridge=BridgeSettings(
            database=tmp_path / "bridge.sqlite3", media_dir=tmp_path / "media"
        ),
        telegram=TelegramSettings(),
        signal=SignalSettings(account="+4912345678"),
        pairs=[
            PairConfig(
                name="family",
                telegram_chat_id=int(TG_CHAT),
                signal_group_id=SG_GROUP,
                forward=ForwardConfig(**forward),
            )
        ],
    )


@pytest.fixture
async def store(tmp_path: Path):
    """Provide an open store on a temporary database."""
    async with Store(tmp_path / "bridge.sqlite3") as store:
        yield store


@pytest.fixture
def sides() -> tuple[FakeSide, FakeSide]:
    """Provide fake Telegram and Signal sides."""
    return FakeSide(TG), FakeSide(SG)


@pytest.fixture
def fast_backoff(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """Make backoff sleeps instant and record the requested delays."""
    delays: list[float] = []
    real_sleep = asyncio.sleep

    async def fake_sleep(self: Bridge, delay: float) -> None:
        delays.append(delay)
        await real_sleep(0)

    monkeypatch.setattr(Bridge, "_backoff_sleep", fake_sleep)
    monkeypatch.setattr(Bridge, "jitter", 0.0)
    return delays


@pytest.fixture
async def bridge(tmp_path, store, sides, fast_backoff):
    """Provide a bridge with started fake sides."""
    telegram, signal = sides
    bridge = Bridge(make_config(tmp_path), store, telegram, signal)
    await telegram.start(bridge.handle_event)
    await signal.start(bridge.handle_event)
    yield bridge
    await bridge.shutdown()


### Event helpers

_counter = 0


def _next() -> int:
    """Return a new unique number."""
    global _counter
    _counter += 1
    return _counter


def tg_msg(text: str = "hello", **kwargs) -> NewMessage:
    """Create a new Telegram message event."""
    n = kwargs.pop("message_id", None) or _next()
    return NewMessage(
        event_id=kwargs.pop("event_id", f"telegram:update:{n}"),
        chat_id=TG_CHAT,
        sender=kwargs.pop("sender", ALICE),
        source=MessageRef(TG, TG_CHAT, str(n)),
        text=text,
        **kwargs,
    )


def sg_msg(text: str = "hi", **kwargs) -> NewMessage:
    """Create a new Signal message event."""
    ts = kwargs.pop("timestamp_ms", None) or 1_700_000_000_000 + _next()
    return NewMessage(
        event_id=kwargs.pop("event_id", f"signal:{BOB.user_id}:{ts}:message"),
        chat_id=SG_GROUP,
        sender=kwargs.pop("sender", BOB),
        source=MessageRef(SG, SG_GROUP, str(ts), BOB.user_id),
        text=text,
        **kwargs,
    )


async def forward(bridge: Bridge, side: FakeSide, event) -> None:
    """Inject an event and wait until the bridge is idle."""
    await side.inject(event)
    await asyncio.wait_for(bridge.wait_idle(), 5)


### New messages


async def test_telegram_message_forwarded_to_signal(bridge, store, sides):
    telegram, signal = sides
    event = tg_msg("hello world")
    await forward(bridge, telegram, event)
    assert len(signal.sent) == 1
    sent = signal.sent[0]
    assert sent.chat_id == SG_GROUP
    assert sent.message.text.startswith("Alice")
    assert sent.message.text.endswith("hello world")
    assert telegram.sent == []
    assert await store.find_counterparts("family", event.source) == sent.refs
    assert await store.is_bridge_message(sent.refs[0])
    assert sent.message.idempotency_key == event.event_id
    assert bridge.status()["counters"]["forwarded"] == 1


async def test_signal_message_forwarded_to_telegram(bridge, store, sides):
    telegram, signal = sides
    event = sg_msg("hi there")
    await forward(bridge, signal, event)
    assert len(telegram.sent) == 1
    assert telegram.sent[0].chat_id == TG_CHAT
    assert telegram.sent[0].message.text.endswith("hi there")
    assert await store.get_user(SG, BOB.user_id) is not None


async def test_unknown_chat_ignored(bridge, sides, caplog):
    telegram, signal = sides
    event = tg_msg()
    event.chat_id = "-999"
    event.source = MessageRef(TG, "-999", "1")
    with caplog.at_level(logging.WARNING, logger=bridge_mod.__name__):
        await forward(bridge, telegram, event)
    assert signal.sent == []
    assert "unknown" in caplog.text.lower()
    assert "hello" not in caplog.text


async def test_duplicate_event_skipped(bridge, sides):
    telegram, signal = sides
    event = tg_msg()
    await forward(bridge, telegram, event)
    await forward(bridge, telegram, event)
    assert len(signal.sent) == 1
    assert bridge.status()["counters"]["duplicates"] == 1


async def test_duplicate_after_restart_skipped(tmp_path, store, sides, fast_backoff):
    telegram, signal = sides
    event = tg_msg()
    first = Bridge(make_config(tmp_path), store, telegram, signal)
    await first.handle_event(event)
    await first.wait_idle()
    await first.shutdown()
    second = Bridge(make_config(tmp_path), store, telegram, signal)
    await second.handle_event(event)
    await second.wait_idle()
    await second.shutdown()
    assert len(signal.sent) == 1


async def test_echo_of_bridge_message_ignored(bridge, sides):
    telegram, signal = sides
    await forward(bridge, telegram, tg_msg())
    sent_ref = signal.sent[0].refs[0]
    echo = NewMessage(
        event_id="signal:echo",
        chat_id=SG_GROUP,
        sender=Sender(SG, "+bridge", "Bridge"),
        source=sent_ref,
        text="Alice: hello",
    )
    await forward(bridge, signal, echo)
    assert telegram.sent == []


async def test_order_preserved_with_transient_errors(bridge, sides, fast_backoff):
    telegram, signal = sides
    signal.fail_next(TransientError("down"), TransientError("down", retry_after=7))
    for i in range(5):
        await telegram.inject(tg_msg(f"msg {i}"))
    await asyncio.wait_for(bridge.wait_idle(), 5)
    texts = [s.message.text for s in signal.sent]
    assert [t[-5:] for t in texts] == [f"msg {i}" for i in range(5)]
    assert fast_backoff[:2] == [1.0, 7.0]
    assert bridge.status()["counters"]["retries"] == 2


async def test_backoff_doubles_and_caps(bridge, sides, fast_backoff):
    telegram, signal = sides
    signal.fail_next(*[TransientError("down") for _ in range(11)])
    await forward(bridge, telegram, tg_msg())
    assert fast_backoff[:5] == [1.0, 2.0, 4.0, 8.0, 16.0]
    assert fast_backoff[-1] == 300.0
    assert max(fast_backoff) == 300.0
    assert len(signal.sent) == 1


async def test_permanent_error_skips_message(bridge, sides, caplog):
    telegram, signal = sides
    signal.fail_next(PermanentError("chat not found"))
    with caplog.at_level(logging.ERROR, logger=bridge_mod.__name__):
        await telegram.inject(tg_msg("first"))
        await telegram.inject(tg_msg("second"))
        await asyncio.wait_for(bridge.wait_idle(), 5)
    assert [s.message.text[-6:] for s in signal.sent] == ["second"]
    assert "chat not found" in caplog.text
    status = bridge.status()
    assert "chat not found" in status["pairs"]["family"]["last_error"]
    assert status["counters"]["failed"] == 1


async def test_unexpected_error_does_not_kill_worker(bridge, sides, caplog):
    telegram, signal = sides
    signal.fail_next(RuntimeError("boom"))
    with caplog.at_level(logging.ERROR, logger=bridge_mod.__name__):
        await telegram.inject(tg_msg("first"))
        await telegram.inject(tg_msg("second"))
        await asyncio.wait_for(bridge.wait_idle(), 5)
    assert [s.message.text[-6:] for s in signal.sent] == ["second"]
    assert "boom" in caplog.text
    assert "Traceback" in caplog.text


async def test_album_parts_all_mapped(bridge, store, sides):
    """All parts of an album map to the forwarded message."""
    telegram, signal = sides
    extra = [MessageRef(TG, TG_CHAT, str(_next())) for _ in range(2)]
    event = tg_msg("album", extra_sources=extra)
    await forward(bridge, telegram, event)
    refs = signal.sent[0].refs
    for source in (event.source, *extra):
        assert await store.find_counterparts("family", source) == refs


async def test_reply_resolved_to_counterpart(bridge, sides):
    telegram, signal = sides
    original = tg_msg("question")
    await forward(bridge, telegram, original)
    counterpart = signal.sent[0].refs[0]
    reply = sg_msg("answer", reply_to=counterpart, reply_preview="question")
    await forward(bridge, signal, reply)
    assert telegram.sent[0].message.reply_to == original.source
    # Replying on Telegram to the forwarded message maps to the Signal original
    tg_reply = tg_msg(
        "more", reply_to=telegram.sent[0].refs[0], reply_preview="Bob: answer"
    )
    await forward(bridge, telegram, tg_reply)
    assert signal.sent[1].message.reply_to is not None
    assert signal.sent[1].message.reply_to.message_id == reply.source.message_id
    # The quote shows the original Signal text, without the sender prefix
    assert signal.sent[1].message.quote_text == "answer"
    # A reply to a Telegram original keeps its text as is
    tg_reply2 = tg_msg("again", reply_to=original.source, reply_preview="question")
    await forward(bridge, telegram, tg_reply2)
    assert signal.sent[2].message.quote_text == "question"


async def test_unknown_reply_target_falls_back_to_quote(bridge, sides, caplog):
    telegram, signal = sides
    reply = tg_msg(
        "answer", reply_to=MessageRef(TG, TG_CHAT, "1"), reply_preview="old question"
    )
    with caplog.at_level(logging.INFO, logger=bridge_mod.__name__):
        await forward(bridge, telegram, reply)
    message = signal.sent[0].message
    assert message.reply_to is None
    assert "old question" in message.text
    assert "reply target" in caplog.text.lower()
    assert "old question" not in caplog.text


async def test_mentions_resolved_via_linked_users(bridge, store, sides):
    telegram, signal = sides
    await store.upsert_user(BOB)
    await store.upsert_user(ALICE)
    await store.link_users(ALICE.user_id, BOB.user_id)
    carol = Sender(TG, "333", "Carol")
    text = "hey @Alice and @Carol"
    event = tg_msg(
        text,
        sender=Sender(TG, "222", "Dave"),
        mentions=[Mention(4, 6, ALICE), Mention(15, 6, carol)],
    )
    await forward(bridge, telegram, event)
    message = signal.sent[0].message
    assert [m.user.user_id for m in message.mentions] == [BOB.user_id]
    assert "@Carol" in message.text


async def test_attachments_deleted_after_forward(bridge, sides, tmp_path):
    telegram, signal = sides
    path = tmp_path / "photo.jpg"
    path.write_bytes(b"jpeg")
    event = tg_msg(
        "", attachments=[Attachment(AttachmentKind.PHOTO, path, "photo.jpg", size=4)]
    )
    await forward(bridge, telegram, event)
    assert len(signal.sent) == 1
    assert signal.sent[0].message.attachments
    assert not path.exists()


async def test_attachments_deleted_after_permanent_failure(bridge, sides, tmp_path):
    telegram, signal = sides
    path = tmp_path / "photo.jpg"
    path.write_bytes(b"jpeg")
    signal.fail_next(PermanentError("too big"))
    event = tg_msg(
        "x", attachments=[Attachment(AttachmentKind.PHOTO, path, "photo.jpg", size=4)]
    )
    await forward(bridge, telegram, event)
    assert signal.sent == []
    assert not path.exists()


async def test_disabled_content_dropped(tmp_path, store, sides, fast_backoff):
    telegram, signal = sides
    bridge = Bridge(make_config(tmp_path, media=False), store, telegram, signal)
    await telegram.start(bridge.handle_event)
    path = tmp_path / "photo.jpg"
    path.write_bytes(b"jpeg")
    event = tg_msg(
        "", attachments=[Attachment(AttachmentKind.PHOTO, path, "photo.jpg", size=4)]
    )
    await forward(bridge, telegram, event)
    await forward(bridge, telegram, tg_msg("text only"))
    await bridge.shutdown()
    assert len(signal.sent) == 1
    assert signal.sent[0].message.text.endswith("text only")
    assert not path.exists()


### Edits


async def test_edit_forwarded(bridge, sides):
    telegram, signal = sides
    original = tg_msg("helo")
    await forward(bridge, telegram, original)
    edit = EditMessage(
        event_id="telegram:update:edit1",
        chat_id=TG_CHAT,
        sender=ALICE,
        target=original.source,
        text="hello",
    )
    await forward(bridge, telegram, edit)
    assert len(signal.edits) == 1
    target, message = signal.edits[0]
    assert target == signal.sent[0].refs[-1]
    assert message.text.endswith("hello")


async def test_edit_of_split_send_uses_first_ref(bridge, sides):
    # The sides return the ref carrying the text or caption first
    telegram, signal = sides
    telegram.refs_per_send = 3
    original = sg_msg("caption")
    await forward(bridge, signal, original)
    edit = EditMessage(
        event_id=f"signal:edit:{_next()}",
        chat_id=SG_GROUP,
        sender=BOB,
        target=original.source,
        text="new caption",
    )
    await forward(bridge, signal, edit)
    assert telegram.edits[0][0] == telegram.sent[0].refs[0]


async def test_failed_and_filtered_events_stay_claimed(
    tmp_path, store, sides, fast_backoff
):
    telegram, signal = sides
    failed = tg_msg("fails")
    filtered = tg_msg(
        "", attachments=[Attachment(AttachmentKind.PHOTO, None, "photo.jpg")]
    )
    first = Bridge(make_config(tmp_path, media=False), store, telegram, signal)
    signal.fail_next(PermanentError("rejected"))
    for event in (failed, filtered):
        await first.handle_event(event)
    await first.wait_idle()
    await first.shutdown()
    second = Bridge(make_config(tmp_path), store, telegram, signal)
    for event in (failed, filtered):
        await second.handle_event(event)
    await second.wait_idle()
    await second.shutdown()
    assert signal.sent == []
    assert second.status()["counters"]["duplicates"] == 2


async def test_send_without_refs_is_an_error(bridge, sides, caplog):
    telegram, signal = sides
    signal.refs_per_send = 0
    with caplog.at_level(logging.ERROR, logger=bridge_mod.__name__):
        await forward(bridge, telegram, tg_msg())
    assert "no message refs" in caplog.text
    assert bridge.status()["counters"]["failed"] == 1


async def test_edit_of_unknown_message_skipped(bridge, sides):
    telegram, signal = sides
    edit = EditMessage(
        event_id="telegram:update:edit2",
        chat_id=TG_CHAT,
        sender=ALICE,
        target=MessageRef(TG, TG_CHAT, "1"),
        text="x",
    )
    await forward(bridge, telegram, edit)
    assert signal.edits == []


async def test_edits_disabled(tmp_path, store, sides, fast_backoff):
    telegram, signal = sides
    bridge = Bridge(make_config(tmp_path, edits=False), store, telegram, signal)
    await telegram.start(bridge.handle_event)
    original = tg_msg("helo")
    await forward(bridge, telegram, original)
    edit = EditMessage(
        event_id="telegram:update:edit3",
        chat_id=TG_CHAT,
        sender=ALICE,
        target=original.source,
        text="hello",
    )
    await forward(bridge, telegram, edit)
    await bridge.shutdown()
    assert signal.edits == []


### Reactions


def reaction(target: MessageRef, emoji: str, remove: bool = False, sender=BOB):
    """Create a reaction event."""
    platform = sender.platform
    chat = TG_CHAT if platform is TG else SG_GROUP
    return Reaction(
        event_id=f"{platform}:reaction:{_next()}",
        chat_id=chat,
        sender=sender,
        target=target,
        emoji=emoji,
        remove=remove,
    )


async def test_native_reaction(bridge, sides):
    telegram, signal = sides
    original = tg_msg()
    await forward(bridge, telegram, original)
    # Bob reacts on Signal to the forwarded message
    await forward(bridge, signal, reaction(signal.sent[0].refs[0], "👍"))
    assert telegram.reactions == [(original.source, "👍", False)]
    assert telegram.reaction_senders == [BOB.user_id]
    await forward(bridge, signal, reaction(signal.sent[0].refs[0], "👍", remove=True))
    assert telegram.reactions[-1] == (original.source, "👍", True)


async def test_emulated_reaction_and_removal(bridge, sides):
    telegram, signal = sides
    telegram.native_emojis = {"👍"}
    original = tg_msg()
    await forward(bridge, telegram, original)
    await forward(bridge, signal, reaction(signal.sent[0].refs[0], "🦄"))
    assert telegram.reactions == []
    assert len(telegram.sent) == 1
    emulated = telegram.sent[0]
    assert emulated.message.reply_to == original.source
    assert emulated.message.idempotency_key.endswith(":reaction")
    assert "🦄" in emulated.message.text
    await forward(bridge, signal, reaction(signal.sent[0].refs[0], "🦄", remove=True))
    assert telegram.deleted == emulated.refs


@pytest.mark.parametrize("emoji", ["hello", "👍 x", ""])
async def test_invalid_reaction_skipped(bridge, sides, caplog, emoji):
    telegram, signal = sides
    await forward(bridge, telegram, tg_msg())
    event = reaction(signal.sent[0].refs[0], emoji)
    with caplog.at_level(logging.INFO, logger=bridge_mod.__name__):
        await forward(bridge, signal, event)
    assert telegram.reactions == []
    assert telegram.sent == []
    assert event.event_id in caplog.text
    if emoji:
        assert emoji not in caplog.text
    assert bridge.status()["counters"]["invalid"] == 1


async def test_reaction_on_unknown_message_ignored(bridge, sides, caplog):
    telegram, signal = sides
    target = MessageRef(SG, SG_GROUP, "123", BOB.user_id)
    event = reaction(target, "🦄")
    with caplog.at_level(logging.INFO, logger=bridge_mod.__name__):
        await forward(bridge, signal, event)
    assert telegram.reactions == []
    assert telegram.sent == []
    # Logged at INFO, like unknown reply and deletion targets, without the emoji
    assert "reaction target" in caplog.text.lower()
    assert event.event_id in caplog.text
    assert "🦄" not in caplog.text


async def test_removal_of_unknown_emulated_reaction_ignored(bridge, sides):
    telegram, signal = sides
    telegram.native_emojis = set()
    await forward(bridge, telegram, tg_msg())
    await forward(bridge, signal, reaction(signal.sent[0].refs[0], "🦄", remove=True))
    assert telegram.sent == []
    assert telegram.deleted == []


async def test_reactions_disabled(tmp_path, store, sides, fast_backoff):
    telegram, signal = sides
    bridge = Bridge(make_config(tmp_path, reactions=False), store, telegram, signal)
    await telegram.start(bridge.handle_event)
    await signal.start(bridge.handle_event)
    await forward(bridge, telegram, tg_msg())
    await forward(bridge, signal, reaction(signal.sent[0].refs[0], "👍"))
    await bridge.shutdown()
    assert telegram.reactions == []


### Deletions


async def test_signal_deletion_forwarded(bridge, sides):
    telegram, signal = sides
    telegram.refs_per_send = 2
    original = sg_msg()
    await forward(bridge, signal, original)
    delete = DeleteMessage(
        event_id="signal:delete:1",
        chat_id=SG_GROUP,
        sender=BOB,
        target=original.source,
    )
    await forward(bridge, signal, delete)
    assert telegram.deleted == telegram.sent[0].refs


async def test_telegram_deletion_forwarded(bridge, sides):
    """A `/delete` on Telegram deletes all Signal copies of the message."""
    telegram, signal = sides
    signal.refs_per_send = 2
    original = tg_msg()
    await forward(bridge, telegram, original)
    delete = DeleteMessage(
        event_id="telegram:update:900",
        chat_id=TG_CHAT,
        sender=ALICE,
        target=original.source,
    )
    await forward(bridge, telegram, delete)
    assert signal.deleted == signal.sent[0].refs
    # The target goes on Telegram only after its copies on Signal
    assert telegram.deleted == [original.source]


async def test_telegram_deletion_of_album_part(bridge, sides):
    """`/delete` on one album part deletes the other parts on Telegram too."""
    telegram, signal = sides
    signal.refs_per_send = 2
    extra = [MessageRef(TG, TG_CHAT, str(_next())) for _ in range(2)]
    original = tg_msg("album", extra_sources=extra)
    await forward(bridge, telegram, original)
    delete = DeleteMessage(
        event_id="telegram:update:901",
        chat_id=TG_CHAT,
        sender=ALICE,
        target=extra[0],
    )
    await forward(bridge, telegram, delete)
    assert signal.deleted == signal.sent[0].refs
    assert telegram.deleted == [extra[0], original.source, extra[1]]


async def test_telegram_deletion_waits_for_signal(bridge, sides):
    """If Signal fails, the target stays on Telegram until the retry."""
    telegram, signal = sides
    original = tg_msg()
    await forward(bridge, telegram, original)
    signal.fail_next(TransientError("flaky"))
    delete = DeleteMessage(
        event_id="telegram:update:902",
        chat_id=TG_CHAT,
        sender=ALICE,
        target=original.source,
    )
    await forward(bridge, telegram, delete)
    assert signal.deleted == signal.sent[0].refs
    assert telegram.deleted == [original.source]


async def test_telegram_deletion_of_unknown_message(bridge, sides):
    """A message unknown to the bridge is still deleted on Telegram."""
    telegram, signal = sides
    target = MessageRef(TG, TG_CHAT, "424242")
    delete = DeleteMessage(
        event_id="telegram:update:903", chat_id=TG_CHAT, sender=ALICE, target=target
    )
    await forward(bridge, telegram, delete)
    assert signal.deleted == []
    assert telegram.deleted == [target]


async def test_telegram_deletion_failure_on_telegram_is_best_effort(
    bridge, sides, caplog
):
    """A failing Telegram deletion is logged and does not fail the event."""
    telegram, signal = sides
    original = tg_msg()
    await forward(bridge, telegram, original)
    telegram.fail_next(PermanentError("chat unavailable: bot was kicked"))
    delete = DeleteMessage(
        event_id="telegram:update:904",
        chat_id=TG_CHAT,
        sender=ALICE,
        target=original.source,
    )
    with caplog.at_level(logging.WARNING):
        await forward(bridge, telegram, delete)
    assert signal.deleted == signal.sent[0].refs
    assert "Could not delete Telegram message" in caplog.text
    assert bridge.status()["counters"]["forwarded"] == 2
    assert bridge.status()["pairs"]["family"]["degraded"] is None


async def test_deletion_of_bridge_message_ignored(bridge, sides):
    telegram, signal = sides
    original = tg_msg()
    await forward(bridge, telegram, original)
    delete = DeleteMessage(
        event_id="signal:delete:2",
        chat_id=SG_GROUP,
        sender=BOB,
        target=signal.sent[0].refs[0],
    )
    await forward(bridge, signal, delete)
    assert telegram.deleted == []


async def test_deletions_disabled(tmp_path, store, sides, fast_backoff):
    telegram, signal = sides
    bridge = Bridge(make_config(tmp_path, deletions=False), store, telegram, signal)
    await signal.start(bridge.handle_event)
    original = sg_msg()
    await forward(bridge, signal, original)
    delete = DeleteMessage(
        event_id="signal:delete:3",
        chat_id=SG_GROUP,
        sender=BOB,
        target=original.source,
    )
    await forward(bridge, signal, delete)
    await bridge.shutdown()
    assert telegram.deleted == []


async def test_telegram_deletion_with_deletions_disabled(
    tmp_path, store, sides, fast_backoff
):
    """With deletions switched off, a `/delete` deletes nothing anywhere."""
    telegram, signal = sides
    bridge = Bridge(make_config(tmp_path, deletions=False), store, telegram, signal)
    await telegram.start(bridge.handle_event)
    original = tg_msg()
    await forward(bridge, telegram, original)
    delete = DeleteMessage(
        event_id="telegram:update:905",
        chat_id=TG_CHAT,
        sender=ALICE,
        target=original.source,
    )
    await forward(bridge, telegram, delete)
    await bridge.shutdown()
    assert signal.deleted == []
    assert telegram.deleted == []


### Chat migration


CONFIG_TOML = f"""\
# Bridge config
[bridge]
database = "bridge.sqlite3"
media_dir = "media"

[telegram]

[signal]
account = "+4912345678"

[[pairs]]
name = "family"  # the family group
telegram_chat_id = {TG_CHAT}
signal_group_id = "{SG_GROUP}"
"""


async def test_chat_migration(tmp_path, store, sides, fast_backoff, caplog):
    telegram, signal = sides
    path = tmp_path / "bridge.toml"
    path.write_text(CONFIG_TOML)
    config_file = ConfigFile(path)
    config_file.load()
    config = config_file.config
    bridge = Bridge(config, store, telegram, signal, config_file=config_file)
    await telegram.start(bridge.handle_event)
    await signal.start(bridge.handle_event)
    original = tg_msg()
    await forward(bridge, telegram, original)
    new_chat = "-1009999"
    event = ChatMigrated(
        event_id="telegram:update:migrate",
        chat_id=TG_CHAT,
        sender=ALICE,
        old_chat_id=TG_CHAT,
        new_chat_id=new_chat,
    )
    with caplog.at_level(logging.WARNING, logger=bridge_mod.__name__):
        await forward(bridge, telegram, event)
    assert "migrat" in caplog.text.lower()
    assert config.pairs[0].telegram_chat_id == int(new_chat)
    assert new_chat in path.read_text()
    assert "# the family group" in path.read_text()
    # The message map is not migrated, since message IDs restart
    assert await store.find_counterparts("family", original.source) == (
        signal.sent[0].refs
    )
    moved = MessageRef(TG, new_chat, original.source.message_id)
    assert await store.find_counterparts("family", moved) == []
    # Messages from Signal now go to the new chat
    await forward(bridge, signal, sg_msg())
    assert telegram.sent[0].chat_id == new_chat
    # Messages from the new chat are accepted
    new_msg = tg_msg("in supergroup")
    new_msg.chat_id = new_chat
    new_msg.source = MessageRef(TG, new_chat, "5")
    await forward(bridge, telegram, new_msg)
    assert signal.sent[-1].message.text.endswith("in supergroup")
    await bridge.shutdown()


async def test_chat_migration_without_config_file(bridge, sides):
    telegram, _ = sides
    event = ChatMigrated(
        event_id="telegram:update:migrate2",
        chat_id=TG_CHAT,
        sender=ALICE,
        old_chat_id=TG_CHAT,
        new_chat_id="-1007777",
    )
    await forward(bridge, telegram, event)
    assert bridge.config.pairs[0].telegram_chat_id == -1007777


### Lifecycle


async def test_run_and_shutdown(tmp_path, store, sides, fast_backoff, monkeypatch):
    telegram, signal = sides
    purges: list[int] = []

    async def purge_expired(retention_days: int) -> int:
        purges.append(retention_days)
        return 0

    monkeypatch.setattr(store, "purge_expired", purge_expired)
    bridge = Bridge(make_config(tmp_path), store, telegram, signal)
    task = asyncio.create_task(bridge.run())
    for _ in range(100):
        if telegram.started and signal.started and purges:
            break
        await asyncio.sleep(0.01)
    assert telegram.started and signal.started
    assert purges == [30]
    assert bridge.status()["running"]
    await forward(bridge, telegram, tg_msg())
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not telegram.started and not signal.started
    assert not bridge.status()["running"]
    assert len(signal.sent) == 1


async def test_shutdown_drains_queue(tmp_path, store, sides, fast_backoff):
    telegram, signal = sides
    bridge = Bridge(make_config(tmp_path), store, telegram, signal)
    await telegram.start(bridge.handle_event)
    for i in range(3):
        await telegram.inject(tg_msg(f"msg {i}"))
    await bridge.shutdown()
    assert len(signal.sent) == 3


async def test_shutdown_timeout_leaves_undelivered(
    tmp_path, store, sides, fast_backoff
):
    telegram, signal = sides
    bridge = Bridge(make_config(tmp_path), store, telegram, signal, drain_timeout=0.05)
    await telegram.start(bridge.handle_event)
    signal.gate = asyncio.Event()  # Signal side hangs
    events = [tg_msg(f"msg {i}") for i in range(3)]
    for event in events:
        await telegram.inject(event)
    assert bridge.status()["queues"]["family:telegram->signal"] >= 2
    await bridge.shutdown()
    assert signal.sent == []
    assert telegram.acked == []
    assert bridge.status()["counters"]["undelivered"] == 3
    # Nothing was marked as processed, so the redelivery after a restart
    # gets forwarded
    for event in events:
        assert not await store.is_processed(event.event_id)
    signal.gate = None
    second = Bridge(make_config(tmp_path), store, telegram, signal)
    for event in events:
        await second.handle_event(event)
    await second.wait_idle()
    await second.shutdown()
    assert [s.message.text[-5:] for s in signal.sent] == ["msg 0", "msg 1", "msg 2"]


async def test_interrupted_send_logged(tmp_path, store, sides, fast_backoff, caplog):
    telegram, signal = sides
    bridge = Bridge(make_config(tmp_path), store, telegram, signal, drain_timeout=0.05)
    await telegram.start(bridge.handle_event)
    signal.gate = asyncio.Event()  # the first send hangs mid-way
    for i in range(2):
        await telegram.inject(tg_msg(f"msg {i}"))
    await asyncio.sleep(0)
    with caplog.at_level(logging.WARNING, logger=bridge_mod.__name__):
        await bridge.shutdown()
    # Only the event whose send had started is reported
    assert caplog.text.count("partially delivered") == 1
    assert bridge.status()["counters"]["interrupted"] == 1


async def test_no_interrupted_warning_without_send(
    tmp_path, store, sides, monkeypatch, caplog
):
    telegram, signal = sides
    waiting = asyncio.Event()

    async def blocking_sleep(self: Bridge, delay: float) -> None:
        # Wait for the retry until shutdown cancels the worker, so that the
        # event cannot run out of injected failures and get forwarded
        waiting.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(Bridge, "_backoff_sleep", blocking_sleep)
    bridge = Bridge(make_config(tmp_path), store, telegram, signal, drain_timeout=0.05)
    await telegram.start(bridge.handle_event)
    signal.fail_next(TransientError("down"))
    await telegram.inject(tg_msg())
    await asyncio.wait_for(waiting.wait(), 5)
    with caplog.at_level(logging.WARNING, logger=bridge_mod.__name__):
        await bridge.shutdown()
    # The event was waiting for a retry, not in the middle of a send
    assert "partially delivered" not in caplog.text
    assert bridge.status()["counters"]["undelivered"] == 1


async def test_status(bridge, sides):
    telegram, _ = sides
    await forward(bridge, telegram, tg_msg())
    status = bridge.status()
    assert status["queues"] == {"family:telegram->signal": 0}
    assert status["pairs"]["family"]["last_error"] is None
    assert status["counters"]["received"] == 1


async def test_events_after_shutdown_refused(tmp_path, store, sides, fast_backoff):
    telegram, signal = sides
    bridge = Bridge(make_config(tmp_path), store, telegram, signal)
    await bridge.shutdown()
    event = tg_msg()
    await bridge.handle_event(event)
    assert signal.sent == []
    # The event was not claimed, so it can be forwarded later
    assert await store.claim_event(event.event_id)


async def test_repeated_and_unknown_chat_migration(bridge, sides, caplog):
    telegram, _ = sides

    def migrated(old: str, new: str) -> ChatMigrated:
        """Create a migration event."""
        return ChatMigrated(
            event_id=f"telegram:update:{_next()}",
            chat_id=old,
            sender=ALICE,
            old_chat_id=old,
            new_chat_id=new,
        )

    await forward(bridge, telegram, migrated(TG_CHAT, "-1005555"))
    # Telegram reports the migration in both chats; the second is a no-op
    await forward(bridge, telegram, migrated(TG_CHAT, "-1005555"))
    with caplog.at_level(logging.WARNING, logger=bridge_mod.__name__):
        await forward(bridge, telegram, migrated("-42", "-1004242"))
    assert "unknown" in caplog.text.lower()
    assert bridge.config.pairs[0].telegram_chat_id == -1005555


### Acknowledgements


def assert_acked_once(side: FakeSide, *events) -> None:
    """Check that each event was acknowledged exactly once."""
    for event in events:
        assert side.acked.count(event.event_id) == 1, event.event_id


async def test_forwarded_and_skipped_events_acked_once(bridge, store, sides):
    telegram, signal = sides
    forwarded = tg_msg()
    await forward(bridge, telegram, forwarded)
    duplicate = tg_msg(event_id=forwarded.event_id)
    unknown = tg_msg()
    unknown.chat_id = "-999"
    echo = NewMessage(
        event_id="signal:echo:ack",
        chat_id=SG_GROUP,
        sender=BOB,
        source=signal.sent[0].refs[0],
    )
    invalid = reaction(signal.sent[0].refs[0], "hello")
    migrated = ChatMigrated(
        event_id="telegram:update:migrate-ack",
        chat_id="-42",
        sender=ALICE,
        old_chat_id="-42",
        new_chat_id="-4242",
    )
    for side, event in [
        (telegram, duplicate),
        (telegram, unknown),
        (signal, echo),
        (signal, invalid),
        (telegram, migrated),
    ]:
        await forward(bridge, side, event)
    assert_acked_once(telegram, unknown, migrated)
    # The duplicate is a separate delivery and gets acknowledged as well
    assert telegram.acked.count(forwarded.event_id) == 2
    assert_acked_once(signal, echo, invalid)
    assert len(telegram.acked) == 4
    assert len(signal.acked) == 2


async def test_filtered_event_acked(tmp_path, store, sides, fast_backoff):
    telegram, signal = sides
    bridge = Bridge(make_config(tmp_path, text=False), store, telegram, signal)
    await telegram.start(bridge.handle_event)
    event = tg_msg("text only")
    await forward(bridge, telegram, event)
    await bridge.shutdown()
    assert signal.sent == []
    assert telegram.acked == [event.event_id]


async def test_failed_events_acked_once(bridge, sides):
    telegram, signal = sides
    signal.fail_next(
        TransientError("down"), PermanentError("rejected"), RuntimeError("boom")
    )
    events = [tg_msg(f"msg {i}") for i in range(3)]
    for event in events:
        await telegram.inject(event)
    await asyncio.wait_for(bridge.wait_idle(), 5)
    assert telegram.acked == [event.event_id for event in events]
    assert len(signal.sent) == 1


async def test_released_events_not_acked(tmp_path, store, sides, fast_backoff):
    telegram, signal = sides
    bridge = Bridge(make_config(tmp_path), store, telegram, signal, drain_timeout=0.05)
    await telegram.start(bridge.handle_event)
    signal.gate = asyncio.Event()
    for i in range(3):
        await telegram.inject(tg_msg(f"msg {i}"))
    await bridge.shutdown()
    assert telegram.acked == []
    # Events arriving after shutdown are refused and not acknowledged either
    await bridge.handle_event(tg_msg())
    assert telegram.acked == []


async def test_leftover_media_purged_on_start(tmp_path, store, sides, fast_backoff):
    telegram, signal = sides
    config = make_config(tmp_path)
    media_dir = config.bridge.media_dir
    (media_dir / "sub").mkdir(parents=True)
    for name in ("a.jpg", "b.ogg"):
        (media_dir / name).write_bytes(b"x")
    (media_dir / "sub" / "keep.jpg").write_bytes(b"x")
    bridge = Bridge(config, store, telegram, signal)
    task = asyncio.create_task(bridge.run())
    for _ in range(100):
        if telegram.started:
            break
        await asyncio.sleep(0.01)
    assert sorted(p.name for p in media_dir.iterdir()) == ["sub"]
    assert (media_dir / "sub" / "keep.jpg").exists()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


### Retry horizon


async def test_retry_gives_up_after_horizon(bridge, sides, monkeypatch, caplog):
    telegram, signal = sides
    now = [1000.0]

    async def sleep(self: Bridge, delay: float) -> None:
        now[0] += delay

    monkeypatch.setattr(Bridge, "_backoff_sleep", sleep)
    bridge.clock = lambda: now[0]
    # Fails for longer than the default horizon of 60 minutes
    signal.fail_next(*[TransientError("down") for _ in range(30)])
    stuck, after = tg_msg("stuck"), tg_msg("after")
    with caplog.at_level(logging.ERROR, logger=bridge_mod.__name__):
        await telegram.inject(stuck)
        await asyncio.wait_for(bridge.wait_idle(), 5)
        # The target is back; later events get forwarded
        signal.failures.clear()
        await forward(bridge, telegram, after)
    assert telegram.acked == [stuck.event_id, after.event_id]
    assert [s.message.text[-5:] for s in signal.sent] == ["after"]
    assert now[0] - 1000.0 >= 3600
    errors = [r.getMessage() for r in caplog.records if r.levelno == logging.ERROR]
    assert len(errors) == 1
    assert stuck.event_id in errors[0] and "family" in errors[0]
    assert "down" in errors[0] and "stuck" not in errors[0].split(stuck.event_id)[1]
    status = bridge.status()
    assert status["counters"]["failed"] == 1
    assert "down" in status["pairs"]["family"]["last_error"]


### Degraded pairs

KICKED = "chat unavailable: bot was kicked"


async def test_pair_degraded_on_chat_unavailable(bridge, sides, caplog):
    telegram, signal = sides
    signal.fail_next(PermanentError(KICKED))
    events = [tg_msg("one"), tg_msg("two")]
    with caplog.at_level(logging.INFO, logger=bridge_mod.__name__):
        for event in events:
            await telegram.inject(event)
        await asyncio.wait_for(bridge.wait_idle(), 5)
        # Events from the other direction are skipped as well
        reverse = sg_msg("three")
        await forward(bridge, signal, reverse)
    errors = [r.getMessage() for r in caplog.records if r.levelno == logging.ERROR]
    assert len(errors) == 1
    assert "family" in errors[0] and "bot was kicked" in errors[0]
    assert signal.attempts == 1
    assert telegram.attempts == 0
    assert signal.sent == [] and telegram.sent == []
    assert telegram.acked == [event.event_id for event in events]
    assert signal.acked == [reverse.event_id]
    assert "skipping" in caplog.text.lower()
    assert "three" not in caplog.text
    status = bridge.status()
    degraded = status["pairs"]["family"]["degraded"]
    assert degraded["reason"] == KICKED
    assert degraded["direction"] == "telegram->signal"
    assert degraded["since"]
    assert KICKED in status["pairs"]["family"]["last_error"]
    assert status["counters"]["skipped"] == 2


async def test_degraded_pair_resumes_after_recheck(bridge, sides, caplog):
    telegram, signal = sides
    signal.fail_next(PermanentError(KICKED))
    await forward(bridge, telegram, tg_msg())
    signal.available = TransientError("timeout")
    await bridge.recheck_degraded()
    signal.available = False
    await bridge.recheck_degraded()
    assert bridge.status()["pairs"]["family"]["degraded"] is not None
    assert signal.availability_checks == [SG_GROUP, SG_GROUP]
    assert telegram.availability_checks == []
    signal.available = True
    with caplog.at_level(logging.WARNING, logger=bridge_mod.__name__):
        await bridge.recheck_degraded()
    assert "resumed" in caplog.text
    assert bridge.status()["pairs"]["family"]["degraded"] is None
    await forward(bridge, telegram, tg_msg("back"))
    assert signal.sent[-1].message.text.endswith("back")
    # Nothing to re-check any more
    await bridge.recheck_degraded()
    assert len(signal.availability_checks) == 3


async def test_recheck_loop_runs_periodically(tmp_path, store, sides, fast_backoff):
    telegram, signal = sides
    bridge = Bridge(make_config(tmp_path), store, telegram, signal)
    bridge.recheck_interval = 0.01
    task = asyncio.create_task(bridge.run())
    for _ in range(100):
        if telegram.started:
            break
        await asyncio.sleep(0.01)
    signal.fail_next(PermanentError(KICKED))
    await forward(bridge, telegram, tg_msg())
    for _ in range(100):
        if bridge.status()["pairs"]["family"]["degraded"] is None:
            break
        await asyncio.sleep(0.01)
    assert bridge.status()["pairs"]["family"]["degraded"] is None
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


### Side health


async def test_side_health(bridge, sides, caplog):
    telegram, signal = sides
    status = bridge.status()["sides"]
    assert status["telegram"] == {
        "ok": None,
        "detail": "not checked yet",
        "checked_at": None,
    }
    await bridge.check_health()
    status = bridge.status()["sides"]
    assert status["telegram"]["ok"] and status["signal"]["ok"]
    assert status["signal"]["checked_at"]
    signal.health_result = TransientError("daemon unreachable")
    telegram.health_result = HealthStatus(TG, False, "bad token")
    with caplog.at_level(logging.WARNING, logger=bridge_mod.__name__):
        await bridge.check_health()
        await bridge.check_health()
    errors = [r.getMessage() for r in caplog.records if r.levelno == logging.ERROR]
    assert len(errors) == 2
    status = bridge.status()["sides"]
    assert status["signal"] == {
        "ok": False,
        "detail": "daemon unreachable",
        "checked_at": status["signal"]["checked_at"],
    }
    assert status["telegram"]["detail"] == "bad token"
    caplog.clear()
    signal.health_result = None
    telegram.health_result = None
    with caplog.at_level(logging.WARNING, logger=bridge_mod.__name__):
        await bridge.check_health()
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 2
    assert bridge.status()["sides"]["signal"]["ok"]


async def test_health_loop_runs_in_run(tmp_path, store, sides, fast_backoff):
    telegram, signal = sides
    bridge = Bridge(make_config(tmp_path), store, telegram, signal)
    task = asyncio.create_task(bridge.run())
    for _ in range(100):
        if bridge.status()["sides"]["signal"]["ok"]:
            break
        await asyncio.sleep(0.01)
    assert bridge.status()["sides"]["signal"]["ok"]
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


### Partial delivery and lookups


async def test_reaction_with_authorless_signal_target_skipped(bridge, sides):
    telegram, signal = sides
    original = sg_msg()
    await forward(bridge, signal, original)
    # Without the author, the strict lookup finds nothing
    target = MessageRef(SG, SG_GROUP, original.source.message_id)
    await forward(bridge, signal, reaction(target, "👍"))
    assert telegram.reactions == []
    assert len(telegram.sent) == 1


async def test_reply_uses_lenient_lookup(bridge, sides):
    telegram, signal = sides
    original = sg_msg("question")
    await forward(bridge, signal, original)
    target = MessageRef(SG, SG_GROUP, original.source.message_id)
    await forward(bridge, signal, sg_msg("answer", reply_to=target))
    assert telegram.sent[1].message.reply_to == telegram.sent[0].refs[0]


async def test_purge_loop_survives_errors(tmp_path, store, sides, monkeypatch, caplog):
    telegram, signal = sides
    calls: list[int] = []
    errors = [sqlite3.OperationalError("locked"), RuntimeError("bug")]

    async def purge_expired(retention_days: int) -> int:
        calls.append(retention_days)
        if errors:
            raise errors.pop(0)
        return 0

    monkeypatch.setattr(store, "purge_expired", purge_expired)
    bridge = Bridge(make_config(tmp_path), store, telegram, signal)
    bridge.purge_interval = 0
    with caplog.at_level(logging.ERROR, logger=bridge_mod.__name__):
        task = asyncio.create_task(bridge.run())
        for _ in range(200):
            if len(calls) >= 3:
                break
            await asyncio.sleep(0.01)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert len(calls) >= 3
    assert "locked" in caplog.text and "bug" in caplog.text


### Processing marks, shutdown order and redelivery


async def run_bridge(bridge: Bridge) -> asyncio.Task:
    """Run the bridge in a task and wait until the sides are started."""
    task = asyncio.create_task(bridge.run())
    for _ in range(100):
        if all(side.started for side in bridge.sides.values()):
            break
        await asyncio.sleep(0.01)
    return task


async def stop_bridge(task: asyncio.Task) -> None:
    """Cancel a running bridge task."""
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


async def test_crash_before_forwarding_redelivers(tmp_path, store, sides, fast_backoff):
    telegram, signal = sides
    crashed = Bridge(make_config(tmp_path), store, telegram, signal)
    signal.gate = asyncio.Event()
    event = tg_msg()
    await crashed.handle_event(event)
    # Simulated crash: the bridge disappears without shutdown
    crashed._closed = True
    for task in crashed._workers.values():
        task.cancel()
    await asyncio.sleep(0)
    assert not await store.is_processed(event.event_id)
    signal.gate = None
    second = Bridge(make_config(tmp_path), store, telegram, signal)
    await second.handle_event(event)
    await second.wait_idle()
    await second.shutdown()
    assert len(signal.sent) == 1
    assert await store.is_processed(event.event_id)


async def test_redelivery_while_in_flight_skipped(bridge, sides):
    telegram, signal = sides
    signal.gate = asyncio.Event()
    event = tg_msg()
    await telegram.inject(event)
    await telegram.inject(event)
    signal.gate.set()
    await asyncio.wait_for(bridge.wait_idle(), 5)
    assert len(signal.sent) == 1
    # Acknowledged once when the original finished, covering the duplicate
    assert telegram.acked == [event.event_id]
    assert bridge.status()["counters"]["duplicates"] == 1


async def test_redelivered_batch_forwards_only_unfinished(bridge, sides):
    telegram, signal = sides
    await forward(bridge, telegram, tg_msg())
    target = signal.sent[0].refs[0]
    first = reaction(target, "👍")
    second = reaction(target, "❤️")
    first.event_id = "signal:bob:123:reaction:0"
    second.event_id = "signal:bob:123:reaction:1"
    await forward(bridge, signal, first)
    # Redelivery of both sub-events; only the second one is new
    await forward(bridge, signal, first)
    await forward(bridge, signal, second)
    assert [r[1] for r in telegram.reactions] == ["👍", "❤️"]
    assert bridge.status()["counters"]["duplicates"] == 1


async def test_shutdown_drains_while_sides_can_send(
    tmp_path, store, sides, fast_backoff
):
    telegram, signal = sides
    bridge = Bridge(make_config(tmp_path), store, telegram, signal)
    task = await run_bridge(bridge)
    signal.fail_next(TransientError("busy"))
    for i in range(3):
        await telegram.inject(tg_msg(f"msg {i}"))
    await stop_bridge(task)
    assert len(signal.sent) == 3
    assert telegram.stopped and signal.stopped
    assert not telegram.receiving


async def test_events_during_stop_receiving_forwarded(
    tmp_path, store, sides, fast_backoff
):
    telegram, signal = sides
    bridge = Bridge(make_config(tmp_path), store, telegram, signal)
    task = await run_bridge(bridge)
    late = sg_msg("late")
    signal.pending_on_stop.append(late)
    await stop_bridge(task)
    assert telegram.sent[0].message.text.endswith("late")
    assert signal.acked == [late.event_id]


async def test_fake_side_refuses_sends_after_stop(sides):
    _, signal = sides
    await signal.stop()
    with pytest.raises(TransientError, match="not connected"):
        await signal.send_message(SG_GROUP, OutgoingMessage(text="x"))


async def test_chat_filter_follows_config(tmp_path, store, sides, fast_backoff):
    telegram, signal = sides
    config = make_config(tmp_path)
    bridge = Bridge(config, store, telegram, signal)
    assert telegram.chat_filter(TG_CHAT)
    assert not telegram.chat_filter("-1")
    assert signal.chat_filter(SG_GROUP)
    assert not signal.chat_filter(TG_CHAT)
    await telegram.start(bridge.handle_event)
    event = ChatMigrated(
        event_id="telegram:update:migrate-filter",
        chat_id=TG_CHAT,
        sender=ALICE,
        old_chat_id=TG_CHAT,
        new_chat_id="-1006666",
    )
    await telegram.inject(event)
    assert telegram.chat_filter("-1006666")
    assert not telegram.chat_filter(TG_CHAT)
    config.pairs[0].enabled = False
    assert not signal.chat_filter(SG_GROUP)
    await bridge.shutdown()


### Error handling details


async def test_plain_permanent_error_does_not_degrade(bridge, sides):
    telegram, signal = sides
    signal.fail_next(PermanentError("message too long"))
    await forward(bridge, telegram, tg_msg())
    await forward(bridge, telegram, tg_msg("next"))
    assert bridge.status()["pairs"]["family"]["degraded"] is None
    assert signal.sent[-1].message.text.endswith("next")


async def test_chat_migrated_error_retries_in_new_chat(
    tmp_path, store, sides, fast_backoff
):
    telegram, signal = sides
    path = tmp_path / "bridge.toml"
    path.write_text(CONFIG_TOML)
    config_file = ConfigFile(path)
    config = config_file.load()
    bridge = Bridge(config, store, telegram, signal, config_file=config_file)
    await signal.start(bridge.handle_event)
    telegram.fail_next(ChatMigratedError("group upgraded", "-1004444"))
    await forward(bridge, signal, sg_msg("hello"))
    await bridge.shutdown()
    assert [m.chat_id for m in telegram.sent] == ["-1004444"]
    assert config.pairs[0].telegram_chat_id == -1004444
    assert "-1004444" in path.read_text()
    assert bridge.status()["counters"]["forwarded"] == 1


async def test_migration_config_error_logged(tmp_path, store, sides, caplog):
    telegram, signal = sides
    # A config file editor which was never loaded raises ConfigError
    config_file = ConfigFile(tmp_path / "missing.toml")
    bridge = Bridge(
        make_config(tmp_path), store, telegram, signal, config_file=config_file
    )
    await telegram.start(bridge.handle_event)
    event = ChatMigrated(
        event_id="telegram:update:migrate-cfg",
        chat_id=TG_CHAT,
        sender=ALICE,
        old_chat_id=TG_CHAT,
        new_chat_id="-1003333",
    )
    with caplog.at_level(logging.WARNING, logger=bridge_mod.__name__):
        await telegram.inject(event)
    assert "retrying later" in caplog.text
    assert bridge.config.pairs[0].telegram_chat_id == -1003333
    await bridge.shutdown()


async def test_delete_continues_after_partial_failure(bridge, sides):
    telegram, signal = sides
    telegram.refs_per_send = 3
    original = sg_msg()
    await forward(bridge, signal, original)
    refs = telegram.sent[0].refs
    # First ref deleted, then a transient error, then the second ref is
    # already gone; the retry must not delete the first ref again
    telegram.fail_next(None, TransientError("flaky"), PermanentError("not found"))
    delete = DeleteMessage(
        event_id="signal:delete:partial",
        chat_id=SG_GROUP,
        sender=BOB,
        target=original.source,
    )
    await forward(bridge, signal, delete)
    assert telegram.deleted == [refs[0], refs[2]]
    assert bridge.status()["counters"]["forwarded"] == 2


async def test_emulated_reaction_removal_survives_retry(bridge, sides):
    telegram, signal = sides
    telegram.native_emojis = set()
    await forward(bridge, telegram, tg_msg())
    target = signal.sent[0].refs[0]
    await forward(bridge, signal, reaction(target, "🦄"))
    emulated = telegram.sent[0].refs[0]
    telegram.fail_next(TransientError("flaky"))
    await forward(bridge, signal, reaction(target, "🦄", remove=True))
    assert telegram.deleted == [emulated]
    # It is gone from the store as well
    await forward(bridge, signal, reaction(target, "🦄", remove=True))
    assert telegram.deleted == [emulated]


async def test_repeated_unexpected_errors_degrade_pair(bridge, sides):
    telegram, signal = sides
    signal.fail_next(ValueError("expected kind"))
    signal.fail_next(*[RuntimeError("bug") for _ in range(5)])
    for i in range(7):
        await telegram.inject(tg_msg(f"msg {i}"))
    await asyncio.wait_for(bridge.wait_idle(), 5)
    status = bridge.status()
    assert status["pairs"]["family"]["degraded"]["reason"] == "internal error"
    assert status["counters"]["failed"] == 6
    assert status["counters"]["skipped"] == 1
    # A re-check does not resume internal errors
    await bridge.recheck_degraded()
    assert bridge.status()["pairs"]["family"]["degraded"] is not None
    assert signal.availability_checks == []


async def test_unexpected_error_counter_resets(bridge, sides):
    telegram, signal = sides
    for _ in range(3):
        signal.fail_next(*[RuntimeError("bug") for _ in range(4)], None)
    for i in range(15):
        await telegram.inject(tg_msg(f"msg {i}"))
    await asyncio.wait_for(bridge.wait_idle(), 5)
    assert bridge.status()["pairs"]["family"]["degraded"] is None
    assert len(signal.sent) == 3


async def test_dead_worker_restarted(bridge, sides, monkeypatch, caplog):
    telegram, signal = sides
    real_deliver = Bridge._deliver
    calls = []

    async def deliver(self: Bridge, item) -> None:
        calls.append(item)
        if len(calls) == 1:
            raise KeyError("bug outside the forwarding code")
        await real_deliver(self, item)

    monkeypatch.setattr(Bridge, "_deliver", deliver)
    lost = tg_msg("lost")
    with caplog.at_level(logging.ERROR, logger=bridge_mod.__name__):
        await telegram.inject(lost)
        await asyncio.wait_for(bridge.wait_idle(), 5)
        await asyncio.sleep(0)
        await forward(bridge, telegram, tg_msg("after"))
    assert "restarting" in caplog.text
    assert [s.message.text[-5:] for s in signal.sent] == ["after"]
    # The lost event was not acknowledged, so it gets redelivered
    assert lost.event_id not in telegram.acked


async def test_dead_background_task_restarted(tmp_path, store, sides, caplog):
    telegram, signal = sides
    calls = []

    class FlakyBridge(Bridge):
        """Bridge whose health check dies once."""

        async def check_health(self) -> None:
            """Fail on the first call."""
            calls.append(1)
            if len(calls) == 1:
                raise KeyError("bug")

    bridge = FlakyBridge(make_config(tmp_path), store, telegram, signal)
    bridge.health_interval = 0.01
    bridge.task_restart_initial = 0.01
    with caplog.at_level(logging.ERROR, logger=bridge_mod.__name__):
        task = await run_bridge(bridge)
        for _ in range(100):
            if len(calls) >= 3:
                break
            await asyncio.sleep(0.01)
        await stop_bridge(task)
    assert len(calls) >= 3
    assert "health" in caplog.text and "restarting" in caplog.text


async def test_acknowledge_errors_logged(bridge, sides, monkeypatch, caplog):
    telegram, signal = sides

    def acknowledge(event_id: str) -> None:
        raise RuntimeError("ack failed")

    monkeypatch.setattr(telegram, "acknowledge", acknowledge)
    with caplog.at_level(logging.ERROR, logger=bridge_mod.__name__):
        await forward(bridge, telegram, tg_msg("one"))
        await forward(bridge, telegram, tg_msg("two"))
    assert "ack failed" in caplog.text
    assert len(signal.sent) == 2


def test_retry_wait(tmp_path):
    bridge = Bridge(make_config(tmp_path), None, FakeSide(TG), FakeSide(SG))
    waits = {bridge._retry_wait(TransientError("x"), 10.0, 1000) for _ in range(50)}
    assert all(8.0 <= w <= 12.0 for w in waits) and len(waits) > 1
    # retry_after is honored, but capped
    assert bridge._retry_wait(TransientError("x", retry_after=42), 1, 1000) == 42
    assert bridge._retry_wait(TransientError("x", retry_after=9999), 1, 1000) == 300
    # Capped at the remaining horizon, but never below the minimum
    assert bridge._retry_wait(TransientError("x", retry_after=60), 1, 20) == 20
    assert bridge._retry_wait(TransientError("x", retry_after=0), 1, 1000) == 0.5
    assert bridge._retry_wait(TransientError("x"), 10.0, 0.1) == 0.5


async def test_trace_log_has_no_content(bridge, sides, caplog):
    telegram, _ = sides
    with caplog.at_level(TRACE, logger=bridge_mod.__name__):
        await forward(bridge, telegram, tg_msg("secret words"))
    assert "NewMessage" in caplog.text
    assert "secret words" not in caplog.text


async def test_disabled_pair_and_unknown_chat_logging(
    tmp_path, store, sides, fast_backoff, caplog
):
    telegram, signal = sides
    config = make_config(tmp_path)
    config.pairs[0].enabled = False
    bridge = Bridge(config, store, telegram, signal)
    await telegram.start(bridge.handle_event)
    with caplog.at_level(logging.DEBUG, logger=bridge_mod.__name__):
        await telegram.inject(tg_msg())
    assert "pair family disabled" in caplog.text
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]
    caplog.clear()
    now = [0.0]
    bridge.clock = lambda: now[0]

    def unknown() -> NewMessage:
        """Create a message from an unknown chat."""
        event = tg_msg()
        event.chat_id = "-555"
        return event

    with caplog.at_level(logging.DEBUG, logger=bridge_mod.__name__):
        await telegram.inject(unknown())
        await telegram.inject(unknown())
        now[0] = 3601.0
        await telegram.inject(unknown())
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 2
    assert len(telegram.acked) == 4
    await bridge.shutdown()


async def test_mapping_failure_still_counts_as_forwarded(
    bridge, store, sides, monkeypatch, caplog
):
    telegram, signal = sides

    async def add_mapping(*args, **kwargs) -> None:
        raise sqlite3.OperationalError("disk full")

    monkeypatch.setattr(store, "add_mapping", add_mapping)
    event = tg_msg()
    with caplog.at_level(logging.ERROR, logger=bridge_mod.__name__):
        await forward(bridge, telegram, event)
    assert "disk full" in caplog.text
    assert len(signal.sent) == 1
    assert bridge.status()["counters"]["forwarded"] == 1
    # Marked as processed by the fallback in _finish
    assert await store.is_processed(event.event_id)


async def test_horizon_clears_backlog(bridge, sides, monkeypatch):
    telegram, signal = sides
    now = [0.0]

    async def sleep(self: Bridge, delay: float) -> None:
        now[0] += delay

    monkeypatch.setattr(Bridge, "_backoff_sleep", sleep)
    bridge.clock = lambda: now[0]
    signal.fail_next(*[TransientError("down") for _ in range(1000)])
    events = [tg_msg(f"msg {i}") for i in range(5)]
    signal.gate = asyncio.Event()  # all events are received at time 0
    for event in events:
        await telegram.inject(event)
    signal.gate.set()
    await asyncio.wait_for(bridge.wait_idle(), 5)
    # The first event retried for one horizon, the others failed right away
    assert 3600 <= now[0] < 3600 * 1.2
    assert telegram.acked == [event.event_id for event in events]
    assert bridge.status()["counters"]["failed"] == 5
    assert signal.sent == []
    # Once the target is back, new events are forwarded again
    signal.failures.clear()
    await forward(bridge, telegram, tg_msg("back"))
    assert signal.sent[0].message.text.endswith("back")


### Disappearing messages


async def test_expired_copy_deleted(bridge, store, sides):
    telegram, signal = sides
    event = sg_msg("vanishing", expires_in=60)
    event.timestamp = datetime.now(UTC) - timedelta(seconds=120)
    await forward(bridge, signal, event)
    copy = telegram.sent[0].refs
    await bridge.sweep_expirations()
    assert telegram.deleted == copy
    assert bridge.status()["counters"]["expired"] == 1
    # Done; a later sweep does nothing
    await bridge.sweep_expirations()
    assert telegram.deleted == copy


async def test_unexpired_copy_kept(bridge, sides):
    telegram, signal = sides
    await forward(bridge, signal, sg_msg("vanishing", expires_in=3600))
    await forward(bridge, signal, sg_msg("normal"))
    await bridge.sweep_expirations()
    assert telegram.deleted == []


async def test_expiry_permanent_error_logged_once(bridge, sides, caplog):
    telegram, signal = sides
    event = sg_msg("vanishing secret", expires_in=1)
    event.timestamp = datetime.now(UTC) - timedelta(seconds=10)
    await forward(bridge, signal, event)
    telegram.fail_next(PermanentError("message too old"))
    with caplog.at_level(logging.WARNING, logger=bridge_mod.__name__):
        await bridge.sweep_expirations()
        await bridge.sweep_expirations()
    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert "too old" in warnings[0]
    assert "secret" not in caplog.text
    assert telegram.attempts == 2  # the send and one deletion attempt


async def test_expiry_transient_error_retried_then_given_up(bridge, sides, caplog):
    telegram, signal = sides
    event = sg_msg("vanishing", expires_in=1)
    event.timestamp = datetime.now(UTC) - timedelta(seconds=10)
    await forward(bridge, signal, event)
    telegram.fail_next(TransientError("down"))
    await bridge.sweep_expirations()
    assert telegram.deleted == []
    await bridge.sweep_expirations()
    assert telegram.deleted == telegram.sent[0].refs
    # A second message which can never be deleted
    other = sg_msg("vanishing too", expires_in=1)
    other.timestamp = datetime.now(UTC) - timedelta(seconds=10)
    await forward(bridge, signal, other)
    telegram.fail_next(*[TransientError("down") for _ in range(10)])
    with caplog.at_level(logging.WARNING, logger=bridge_mod.__name__):
        for _ in range(7):
            await bridge.sweep_expirations()
    assert "Giving up" in caplog.text
    assert bridge.status()["counters"]["expiry_failed"] == 1
    assert len(telegram.failures) == 5  # 5 attempts, then given up


async def test_expiry_catch_up_after_restart(tmp_path, store, sides, fast_backoff):
    telegram, signal = sides
    target = MessageRef(TG, TG_CHAT, "77")
    source = MessageRef(SG, SG_GROUP, "1700000000000", BOB.user_id)
    await store.add_mapping(
        "family",
        SG,
        source,
        [target],
        expires_at=datetime.now(UTC) - timedelta(hours=1),
    )
    bridge = Bridge(make_config(tmp_path), store, telegram, signal)
    task = await run_bridge(bridge)
    for _ in range(100):
        if telegram.deleted:
            break
        await asyncio.sleep(0.01)
    await stop_bridge(task)
    assert telegram.deleted == [target]


async def test_intake_error_allows_redelivery(bridge, store, sides, monkeypatch):
    telegram, signal = sides
    real = store.is_processed
    calls = []

    async def is_processed(event_id: str) -> bool:
        calls.append(event_id)
        if len(calls) == 1:
            raise sqlite3.OperationalError("locked")
        return await real(event_id)

    monkeypatch.setattr(store, "is_processed", is_processed)
    event = tg_msg()
    with pytest.raises(sqlite3.OperationalError):
        await telegram.inject(event)
    await forward(bridge, telegram, event)
    assert len(signal.sent) == 1


async def test_side_health_detail_redacted(bridge, sides):
    telegram, _ = sides
    token = "123456789:" + "A" * 35
    telegram.health_result = HealthStatus(
        TG, False, f"polling stopped: InvalidToken('{token}')"
    )
    await bridge.check_health()
    detail = bridge.status()["sides"]["telegram"]["detail"]
    assert token not in detail
    assert detail.startswith("polling stopped")


### Config reload

FRIENDS_TOML = """
[[pairs]]
name = "friends"
telegram_chat_id = -1002222
signal_group_id = "ZnJpZW5kcw=="
"""


def config_bridge(tmp_path, store, sides, text: str = CONFIG_TOML) -> Bridge:
    """Create a bridge using a config file in `tmp_path`."""
    telegram, signal = sides
    path = tmp_path / "bridge.toml"
    path.write_text(text)
    config_file = ConfigFile(path)
    config = config_file.load()
    return Bridge(config, store, telegram, signal, config_file=config_file)


async def test_removed_pair_stops_queued_events(
    tmp_path, store, sides, monkeypatch, caplog
):
    telegram, signal = sides
    bridge = config_bridge(tmp_path, store, sides, CONFIG_TOML + FRIENDS_TOML)
    await telegram.start(bridge.handle_event)
    in_backoff = asyncio.Event()
    resume = asyncio.Event()

    async def sleep(self: Bridge, delay: float) -> None:
        in_backoff.set()
        await resume.wait()

    monkeypatch.setattr(Bridge, "_backoff_sleep", sleep)
    signal.fail_next(TransientError("down"))
    events = [tg_msg("one"), tg_msg("two")]
    for event in events:
        await telegram.inject(event)
    await asyncio.wait_for(in_backoff.wait(), 5)
    # The family pair gets removed while its first event is in backoff
    (tmp_path / "bridge.toml").write_text(
        CONFIG_TOML.split("[[pairs]]")[0] + FRIENDS_TOML
    )
    with caplog.at_level(logging.INFO, logger=bridge_mod.__name__):
        await bridge.reload_config()
        resume.set()
        await asyncio.wait_for(bridge.wait_idle(), 5)
    assert signal.sent == []
    assert telegram.acked == [event.event_id for event in events]
    assert caplog.text.count("removed/disabled in config") == 3
    assert bridge.status()["counters"]["skipped"] == 2
    assert not telegram.chat_filter(TG_CHAT)
    assert telegram.chat_filter("-1002222")
    await bridge.shutdown()


async def test_disabled_pair_applied_within_interval(tmp_path, store, sides):
    telegram, signal = sides
    bridge = config_bridge(tmp_path, store, sides)
    bridge.config_reload_interval = 0.01
    task = await run_bridge(bridge)
    path = tmp_path / "bridge.toml"
    path.write_text(path.read_text() + "enabled = false\n")
    for _ in range(100):
        if not bridge.config.pairs[0].enabled:
            break
        await asyncio.sleep(0.01)
    assert not bridge.config.pairs[0].enabled
    event = tg_msg()
    await telegram.inject(event)
    await stop_bridge(task)
    assert signal.sent == []
    assert event.event_id in telegram.acked


async def test_renamed_pair_counts_as_removed(tmp_path, store, sides, caplog):
    bridge = config_bridge(tmp_path, store, sides)
    path = tmp_path / "bridge.toml"
    path.write_text(path.read_text().replace('"family"', '"relatives"'))
    with caplog.at_level(logging.INFO, logger=bridge_mod.__name__):
        await bridge.reload_config()
    assert not bridge.config.pairs[0].enabled
    assert "restart to apply" in caplog.text


async def test_added_pair_needs_restart(tmp_path, store, sides, caplog):
    telegram, signal = sides
    bridge = config_bridge(tmp_path, store, sides)
    await telegram.start(bridge.handle_event)
    path = tmp_path / "bridge.toml"
    path.write_text(CONFIG_TOML + FRIENDS_TOML)
    with caplog.at_level(logging.INFO, logger=bridge_mod.__name__):
        await bridge.reload_config()
        await bridge.reload_config()
    assert caplog.text.count("restart to apply additions/changes") == 1
    assert [p.name for p in bridge.config.pairs] == ["family"]
    assert bridge.config.pairs[0].enabled
    event = tg_msg()
    event.chat_id = "-1002222"
    await telegram.inject(event)
    assert signal.sent == []
    await bridge.shutdown()


async def test_invalid_config_keeps_pairs(tmp_path, store, sides, caplog):
    bridge = config_bridge(tmp_path, store, sides)
    path = tmp_path / "bridge.toml"
    # A half-edited file without the pairs
    path.write_text(CONFIG_TOML.split("[[pairs]]")[0] + "[[pairs]\n")
    with caplog.at_level(logging.ERROR, logger=bridge_mod.__name__):
        await bridge.reload_config()
        await bridge.reload_config()
    assert bridge.config.pairs[0].enabled
    errors = [r for r in caplog.records if r.levelno == logging.ERROR]
    assert len(errors) == 1
    # An unreadable file is treated the same way
    caplog.clear()
    path.write_text(CONFIG_TOML.split("[[pairs]]")[0])
    path.chmod(0)
    try:
        if os.access(path, os.R_OK):
            pytest.skip("running with permissions to read any file")
        with caplog.at_level(logging.ERROR, logger=bridge_mod.__name__):
            await bridge.reload_config()
            await bridge.reload_config()
    finally:
        path.chmod(0o600)
    assert bridge.config.pairs[0].enabled
    errors = [r for r in caplog.records if r.levelno == logging.ERROR]
    assert len(errors) == 1
    # Valid again: the removal now takes effect
    await bridge.reload_config()
    assert not bridge.config.pairs[0].enabled


async def test_migration_keeps_file_changes(tmp_path, store, sides):
    telegram, _ = sides
    bridge = config_bridge(tmp_path, store, sides, CONFIG_TOML + FRIENDS_TOML)
    await telegram.start(bridge.handle_event)
    path = tmp_path / "bridge.toml"
    # The friends pair gets removed after the bridge started
    path.write_text(CONFIG_TOML)
    event = ChatMigrated(
        event_id="telegram:update:migrate-locked",
        chat_id=TG_CHAT,
        sender=ALICE,
        old_chat_id=TG_CHAT,
        new_chat_id="-1008888",
    )
    await telegram.inject(event)
    text = path.read_text()
    assert "-1008888" in text
    assert "friends" not in text
    assert "# the family group" in text
    assert bridge.config.pairs[0].telegram_chat_id == -1008888
    await bridge.shutdown()


async def test_migration_save_waits_for_lock(tmp_path, store, sides, caplog):
    telegram, signal = sides
    bridge = config_bridge(tmp_path, store, sides)
    bridge.config_lock_timeout = 0.05
    await telegram.start(bridge.handle_event)
    await signal.start(bridge.handle_event)
    path = tmp_path / "bridge.toml"
    lock_fd = os.open(path.with_name(path.name + ".lock"), os.O_RDWR | os.O_CREAT)
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX)
        event = ChatMigrated(
            event_id="telegram:update:migrate-busy",
            chat_id=TG_CHAT,
            sender=ALICE,
            old_chat_id=TG_CHAT,
            new_chat_id="-1007070",
        )
        with caplog.at_level(logging.WARNING, logger=bridge_mod.__name__):
            await telegram.inject(event)
            # Still locked: retried on the reload tick, pair not "removed"
            await bridge.reload_config()
        assert "retrying later" in caplog.text
        assert "-1007070" not in path.read_text()
        assert bridge.config.pairs[0].telegram_chat_id == -1007070
        assert bridge.config.pairs[0].enabled
        # The bridge keeps forwarding meanwhile
        await forward(bridge, signal, sg_msg("still running"))
        assert telegram.sent[0].chat_id == "-1007070"
    finally:
        os.close(lock_fd)
    await bridge.reload_config()
    assert "-1007070" in path.read_text()
    assert bridge.config.pairs[0].enabled
    await bridge.shutdown()


async def test_removal_applied_while_migration_pending(tmp_path, store, sides, caplog):
    telegram, _ = sides
    bridge = config_bridge(tmp_path, store, sides, CONFIG_TOML + FRIENDS_TOML)
    bridge.config_lock_timeout = 0.05
    await telegram.start(bridge.handle_event)
    path = tmp_path / "bridge.toml"
    lock_fd = os.open(path.with_name(path.name + ".lock"), os.O_RDWR | os.O_CREAT)
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX)
        event = ChatMigrated(
            event_id="telegram:update:migrate-pending",
            chat_id=TG_CHAT,
            sender=ALICE,
            old_chat_id=TG_CHAT,
            new_chat_id="-1006060",
        )
        with caplog.at_level(logging.DEBUG, logger=bridge_mod.__name__):
            await telegram.inject(event)
            # The friends pair gets removed while the migration is pending
            path.write_text(CONFIG_TOML)
            await bridge.reload_config()
            await bridge.reload_config()
        family, friends = bridge.config.pairs
        assert family.enabled and family.telegram_chat_id == -1006060
        assert not friends.enabled
        warnings = [
            r
            for r in caplog.records
            if r.levelno == logging.WARNING and "retrying later" in r.getMessage()
        ]
        assert len(warnings) == 1
        assert caplog.text.count("retrying later") == 3
        # Disabling the migrating pair applies right away as well
        path.write_text(CONFIG_TOML + "enabled = false\n")
        await bridge.reload_config()
        assert not family.enabled
    finally:
        os.close(lock_fd)
    await bridge.shutdown()


### Robustness of maintenance tasks


async def test_concurrent_migration_saves(tmp_path, store, sides):
    bridge = config_bridge(tmp_path, store, sides, CONFIG_TOML + FRIENDS_TOML)
    bridge._pending_migrations = {int(TG_CHAT): -1001111, -1002222: -1003333}
    results = await asyncio.gather(
        bridge._save_pending_migrations(), bridge._save_pending_migrations()
    )
    assert results == [True, True]
    text = (tmp_path / "bridge.toml").read_text()
    assert "-1001111" in text and "-1003333" in text
    assert bridge._pending_migrations == {}


async def test_background_restart_backoff(tmp_path, store, sides, caplog):
    telegram, signal = sides
    calls = []

    class BrokenBridge(Bridge):
        """Bridge whose health loop always dies."""

        async def _health_loop(self) -> None:
            """Die right away."""
            calls.append(asyncio.get_running_loop().time())
            raise KeyError("bug")

    bridge = BrokenBridge(make_config(tmp_path), store, telegram, signal)
    bridge.task_restart_initial = 0.02
    bridge.task_restart_max = 0.08
    with caplog.at_level(logging.ERROR, logger=bridge_mod.__name__):
        task = await run_bridge(bridge)
        await asyncio.sleep(0.4)
        await stop_bridge(task)
    # Delays 0.02, 0.04, 0.08, 0.08, ... instead of a tight loop
    assert 3 <= len(calls) <= 10
    gaps = [b - a for a, b in zip(calls, calls[1:], strict=False)]
    assert gaps[0] >= 0.015 and gaps[2] >= 0.07


async def test_restart_backoff_reset_after_healthy_run(tmp_path, store, sides):
    telegram, signal = sides
    bridge = Bridge(make_config(tmp_path), store, telegram, signal)
    assert (bridge.task_restart_max, bridge.task_healthy_after) == (60.0, 300.0)
    assert bridge.config_lock_timeout == 3.0
    bridge.task_restart_initial = 0.01
    now = [0.0]
    bridge.clock = lambda: now[0]
    deaths = []
    proceed = asyncio.Event()

    async def flaky() -> None:
        """Die, after waiting for the test on the third run; then hang."""
        deaths.append(now[0])
        if len(deaths) == 3:
            await proceed.wait()
        elif len(deaths) > 3:
            await asyncio.Event().wait()
        raise KeyError("bug")

    bridge._start_task("flaky", flaky)
    for _ in range(100):
        if len(deaths) == 3:
            break
        await asyncio.sleep(0.01)
    assert bridge._task_restarts["flaky"] == 0.04
    # The third run lasts long enough to count as healthy
    now[0] = 1000.0
    proceed.set()
    for _ in range(100):
        if len(deaths) == 4:
            break
        await asyncio.sleep(0.01)
    assert bridge._task_restarts["flaky"] == 0.02
    await bridge.shutdown()


async def test_unexpected_health_error_does_not_kill_checks(bridge, sides, caplog):
    telegram, signal = sides
    signal.health_result = RuntimeError("buggy side")
    with caplog.at_level(logging.ERROR, logger=bridge_mod.__name__):
        await bridge.check_health()
    status = bridge.status()["sides"]
    assert status["signal"]["ok"] is False
    assert "RuntimeError" in status["signal"]["detail"]
    assert status["telegram"]["ok"] is True
    assert "Traceback" in caplog.text
    signal.health_result = OSError("socket closed")
    await bridge.check_health()
    assert "socket closed" in bridge.status()["sides"]["signal"]["detail"]


async def test_expiry_retry_skips_deleted_copies(bridge, sides):
    telegram, signal = sides
    telegram.refs_per_send = 3
    event = sg_msg("vanishing", expires_in=1)
    event.timestamp = datetime.now(UTC) - timedelta(seconds=10)
    await forward(bridge, signal, event)
    refs = telegram.sent[0].refs
    telegram.fail_next(None, TransientError("down"))
    await bridge.sweep_expirations()
    assert telegram.deleted == refs[:1]
    await bridge.sweep_expirations()
    assert telegram.deleted == refs
    assert bridge._expiry_deleted == {}


async def test_expiry_unexpected_error_counts_as_attempt(bridge, sides, caplog):
    telegram, signal = sides
    first = sg_msg("one", expires_in=1)
    second = sg_msg("two", expires_in=1)
    for event in (first, second):
        event.timestamp = datetime.now(UTC) - timedelta(seconds=10)
        await forward(bridge, signal, event)
    telegram.fail_next(RuntimeError("bug"))
    with caplog.at_level(logging.ERROR, logger=bridge_mod.__name__):
        await bridge.sweep_expirations()
    assert "Traceback" in caplog.text
    # The sweep went on with the next expiry
    assert telegram.deleted == telegram.sent[1].refs
    await bridge.sweep_expirations()
    assert telegram.deleted == telegram.sent[1].refs + telegram.sent[0].refs


async def test_last_error_redacted(bridge, sides):
    telegram, signal = sides
    token = "123456789:" + "B" * 35
    signal.fail_next(PermanentError(f"bad request for bot{token}"))
    await forward(bridge, telegram, tg_msg())
    last_error = bridge.status()["pairs"]["family"]["last_error"]
    assert token not in last_error
    assert last_error.startswith("PermanentError")
