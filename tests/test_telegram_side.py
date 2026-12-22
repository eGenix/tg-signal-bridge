"""Tests for the Telegram side, run against a fake Bot API (HTTP layer)."""

import asyncio
import logging
from pathlib import Path
from typing import Any

import pytest
import telegram
from fakes.telegram_api import BOT_ID, BOT_USER, ApiFailure, FakeBotApi
from telegram import MessageEntity, Update
from telegram.ext import AIORateLimiter

from tg_signal_bridge import telegram_side
from tg_signal_bridge.config import TelegramSettings
from tg_signal_bridge.formatting import utf16_len
from tg_signal_bridge.model import (
    Attachment,
    AttachmentKind,
    BridgeEvent,
    ChatMigrated,
    ChatMigratedError,
    DeleteMessage,
    EditMessage,
    Mention,
    MessageRef,
    NewMessage,
    OutgoingMessage,
    PermanentError,
    Platform,
    Reaction,
    Sender,
    StyleKind,
    TextStyle,
    TransientError,
)
from tg_signal_bridge.telegram_side import (
    ALLOWED_UPDATES,
    BOT_API_DOWNLOAD_LIMIT,
    CHAT_UNAVAILABLE,
    TelegramSide,
    normalize_reaction,
    split_text,
    styles_to_entities,
)

CHAT_ID = -1001234567890
ALICE = {"id": 111, "is_bot": False, "first_name": "Alice", "username": "alice"}
BOB = {"id": 222, "is_bot": False, "first_name": "Bob", "last_name": "B"}
OTHER_BOT = {"id": 333, "is_bot": True, "first_name": "Helper"}
GROUP = {"id": CHAT_ID, "type": "supergroup", "title": "Family"}
CHAT_FULL_INFO = {
    **GROUP,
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


### Fixtures and helpers


def message(message_id: int = 1, sender: dict | None = ALICE, **fields: Any) -> dict:
    """Return the JSON of a group message."""
    data = {
        "message_id": message_id,
        "date": 1_700_000_000,
        "chat": GROUP,
        **fields,
    }
    if sender is not None:
        data["from"] = sender
    return data


def tg_ref(message_id: int, chat_id: int = CHAT_ID) -> MessageRef:
    """Return a Telegram message ref."""
    return MessageRef(Platform.TELEGRAM, str(chat_id), str(message_id))


@pytest.fixture
def api() -> FakeBotApi:
    """The fake Bot API."""
    return FakeBotApi()


@pytest.fixture
def events() -> list[BridgeEvent]:
    """Events delivered by the side."""
    return []


@pytest.fixture
async def side(api: FakeBotApi, events: list, tmp_path: Path) -> TelegramSide:
    """A started Telegram side using the fake API."""

    async def sink(event: BridgeEvent) -> None:
        events.append(event)

    tg = TelegramSide(
        "",
        TelegramSettings(album_delay=0.05),
        tmp_path / "media",
        max_download_size=1000,
        bot=api.make_bot(),
    )
    await tg.start(sink)
    yield tg
    await tg.stop()


async def feed(side: TelegramSide, update_id: int, **update: Any) -> None:
    """Pass one update (JSON) to the side."""
    data = {"update_id": update_id, **update}
    await side.handle_update(Update.de_json(data, side.bot))


### Pure helpers


def test_utf16_len():
    assert utf16_len("abc") == 3
    assert utf16_len("a😀") == 3


def test_split_text_short_text_unchanged():
    entity = MessageEntity(MessageEntity.BOLD, 0, 2)
    assert split_text("hello", [entity], 10) == [("hello", [entity])]


def test_split_text_prefers_spaces_and_clips_entities():
    text = "aaaa bbbb cccc"
    entities = [MessageEntity(MessageEntity.BOLD, 2, 6)]
    chunks = split_text(text, entities, 6)
    assert [chunk for chunk, _ in chunks] == ["aaaa ", "bbbb ", "cccc"]
    assert [(e.offset, e.length) for e in chunks[0][1]] == [(2, 3)]
    assert [(e.offset, e.length) for e in chunks[1][1]] == [(0, 3)]
    assert chunks[2][1] == []


def test_split_text_never_splits_surrogate_pairs():
    text = "a" + "😀" * 5
    chunks = split_text(text, [], 4)
    assert "".join(chunk for chunk, _ in chunks) == text
    assert all(utf16_len(chunk) <= 4 for chunk, _ in chunks)
    assert chunks[0][0] == "a😀"


def test_split_text_rejects_tiny_limit():
    with pytest.raises(ValueError):
        split_text("abc", [], 1)


def test_styles_to_entities():
    styles = [
        TextStyle(0, 3, StyleKind.BOLD),
        TextStyle(4, 2, StyleKind.LINK, "https://example.org"),
        TextStyle(6, 5, StyleKind.CODE_BLOCK, "python"),
        TextStyle(0, 1, StyleKind.QUOTE),
        TextStyle(1, 1, StyleKind.SPOILER),
        TextStyle(1, 1, StyleKind.UNDERLINE),
        TextStyle(1, 1, StyleKind.LINK),  # no URL -> skipped
    ]
    mention = Mention(12, 4, Sender(Platform.TELEGRAM, "111", "Alice"))
    foreign = Mention(0, 1, Sender(Platform.SIGNAL, "uuid-1", "Sig"))
    entities = styles_to_entities(styles, [mention, foreign])
    by_type = {e.type: e for e in entities}
    assert by_type[MessageEntity.TEXT_LINK].url == "https://example.org"
    assert by_type[MessageEntity.PRE].language == "python"
    assert MessageEntity.BLOCKQUOTE in by_type
    assert MessageEntity.SPOILER in by_type
    assert MessageEntity.UNDERLINE in by_type
    assert by_type[MessageEntity.TEXT_MENTION].user.id == 111
    assert len(entities) == 7
    assert [e.offset for e in entities] == sorted(e.offset for e in entities)


def test_normalize_reaction():
    assert normalize_reaction("👍") == "👍"
    assert normalize_reaction("❤️") == "❤"  # variation selector stripped
    assert normalize_reaction("🫠") is None


def test_production_side_uses_rate_limiter(tmp_path):
    tg = TelegramSide("123:abc", TelegramSettings(), tmp_path, max_download_size=10**9)
    assert isinstance(tg.bot.rate_limiter, AIORateLimiter)
    assert tg.max_download_size == BOT_API_DOWNLOAD_LIMIT


def test_constructor_validation(tmp_path):
    with pytest.raises(ValueError):
        TelegramSide("", TelegramSettings(), tmp_path, max_download_size=1)
    with pytest.raises(ValueError):
        TelegramSide("1:a", TelegramSettings(), tmp_path, max_download_size=-1)


### Polling


async def wait_until(condition, timeout: float = 3.0) -> None:
    """Wait until `condition()` is true."""
    for _ in range(int(timeout / 0.01)):
        if condition():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("condition not met in time")


def offsets(api: FakeBotApi) -> list:
    """Return the offsets of all getUpdates calls."""
    return [call.params.get("offset") for call in api.calls_to("getUpdates")]


@pytest.fixture
def make_side(api, events, tmp_path):
    """Return a factory for Telegram sides sharing the fake API."""

    async def sink(event):
        events.append(event)

    async def make(album_delay: float = 0.05) -> TelegramSide:
        tg = TelegramSide(
            "",
            TelegramSettings(album_delay=album_delay),
            tmp_path / "media",
            max_download_size=100,
            bot=api.make_bot(),
        )
        await tg.start(sink)
        return tg

    return make


async def test_polling_confirms_batch_only_after_all_acks(api, events, make_side):
    api.updates = [
        {"update_id": 10, "message": message(1, text="first")},
        {"update_id": 11, "message": message(2, text="second")},
        {"update_id": 12, "message": message(3, sender=OTHER_BOT, text="bot")},
    ]
    tg = await make_side()
    try:
        await wait_until(lambda: len(events) == 2)
        assert [e.text for e in events] == ["first", "second"]
        assert [e.event_id for e in events] == [
            "telegram:update:10",
            "telegram:update:11",
        ]
        await asyncio.sleep(0.05)
        # Not confirmed before the acks: only the initial poll happened
        assert offsets(api) == [None]
        tg.acknowledge("telegram:update:10")
        await asyncio.sleep(0.05)
        assert offsets(api) == [None]
        tg.acknowledge("telegram:update:11")
        await wait_until(lambda: 13 in offsets(api))
    finally:
        await tg.stop()
    first = api.calls_to("getUpdates")[0]
    assert first.params["allowed_updates"] == ALLOWED_UPDATES
    assert first.params["timeout"] == 30
    # Pending updates must not be dropped
    for call in api.calls_to("deleteWebhook"):
        assert call.params.get("drop_pending_updates") is not True
    assert len(events) == 2


async def test_restart_redelivers_unacked_updates(api, events, make_side):
    api.updates = [
        {"update_id": 10, "message": message(1, text="first")},
        {"update_id": 11, "message": message(2, text="second")},
    ]
    tg = await make_side()
    await wait_until(lambda: len(events) == 2)
    tg.acknowledge("telegram:update:10")
    await tg.stop()
    assert all(offset is None for offset in offsets(api))

    events.clear()
    tg = await make_side()
    try:
        await wait_until(lambda: len(events) == 2)
        assert [e.event_id for e in events] == [
            "telegram:update:10",
            "telegram:update:11",
        ]
        for event in events:
            tg.acknowledge(event.event_id)
        await wait_until(lambda: 12 in offsets(api))
    finally:
        await tg.stop()


async def test_batch_waits_for_reaction_and_album_acks(api, events, make_side):
    api.files.update({"a": b"AAA", "b": b"BBB"})
    api.updates = [
        {
            "update_id": 1,
            "message_reaction": {
                "chat": GROUP,
                "message_id": 5,
                "user": BOB,
                "date": 1_700_000_000,
                "old_reaction": [],
                "new_reaction": [
                    {"type": "emoji", "emoji": "👍"},
                    {"type": "emoji", "emoji": "🔥"},
                ],
            },
        },
        {"update_id": 2, "message": album_part(1, "a")},
        {"update_id": 3, "message": album_part(2, "b")},
    ]
    tg = await make_side()
    try:
        await wait_until(lambda: len(events) == 3)
        assert len(events[2].attachments) == 2
        for event in events[:2]:
            tg.acknowledge(event.event_id)
        await asyncio.sleep(0.05)
        assert offsets(api) == [None]
        tg.acknowledge(events[2].event_id)
        await wait_until(lambda: 4 in offsets(api))
    finally:
        await tg.stop()


async def test_polling_retries_after_network_errors(
    api, events, make_side, monkeypatch, caplog
):
    monkeypatch.setattr(telegram_side, "POLL_BACKOFF_MIN", 0.01)
    api.fail("getUpdates", 502, "Bad Gateway")
    api.updates = [{"update_id": 1, "message": message(1, text="after error")}]
    tg = await make_side()
    try:
        await wait_until(lambda: len(events) == 1)
    finally:
        await tg.stop()
    assert any("polling failed" in r.getMessage() for r in caplog.records)


async def test_crashed_polling_task_is_restarted(
    api, events, make_side, monkeypatch, caplog
):
    monkeypatch.setattr(telegram_side, "POLL_RESTART_DELAY", 0.1)
    tg = await make_side()
    original = tg._wait_for_batch
    crashes = [RuntimeError("bug")]

    async def wait_for_batch():
        if crashes:
            raise crashes.pop()
        await original()

    monkeypatch.setattr(tg, "_wait_for_batch", wait_for_batch)
    api.updates = [{"update_id": 1, "message": message(1, text="hi")}]
    try:
        await wait_until(lambda: not crashes)
        await asyncio.sleep(0.02)
        status = await tg.health()
        assert not status.ok and "crashed" in status.detail
        # Delivered before the crash and again after the restart
        await wait_until(lambda: len(events) == 2)
        assert events[0].event_id == events[1].event_id
        tg.acknowledge(events[0].event_id)
        await wait_until(lambda: 2 in offsets(api))
        assert (await tg.health()).ok
    finally:
        await tg.stop()
    assert any("restarting" in r.getMessage() for r in caplog.records)


async def test_conflict_makes_health_fail_until_poll_succeeds(
    api, make_side, monkeypatch
):
    monkeypatch.setattr(telegram_side, "POLL_BACKOFF_MAX", 0.1)
    gate = asyncio.Event()

    async def get_updates(params):
        await gate.wait()
        await asyncio.sleep(0.01)  # long polling
        return []

    api.fail("getUpdates", 409, "Conflict: terminated by other getUpdates request")
    tg = await make_side()
    try:
        api.handlers["getUpdates"] = get_updates
        await wait_until(lambda: len(api.calls_to("getUpdates")) >= 2)
        status = await tg.health()
        assert not status.ok and "another instance" in status.detail
        gate.set()
        await wait_until(lambda: tg._poll_problem is None)
        assert (await tg.health()).ok
    finally:
        gate.set()
        await tg.stop()


async def test_invalid_poll_response_is_transient(
    api, events, make_side, monkeypatch, caplog
):
    monkeypatch.setattr(telegram_side, "POLL_BACKOFF_MIN", 0.01)
    api.fail_raw("getUpdates", 200, b"<html>not json</html>")
    api.updates = [{"update_id": 1, "message": message(1, text="hi")}]
    tg = await make_side()
    try:
        await wait_until(lambda: len(events) == 1)
        assert not tg._poll_task.done()
    finally:
        await tg.stop()
    assert any("polling failed" in r.getMessage() for r in caplog.records)


async def test_album_stays_unconfirmed_during_slow_download(
    api, events, make_side, monkeypatch
):
    monkeypatch.setattr(telegram_side, "POLL_BACKOFF_MIN", 0.01)
    api.files.update({"a": b"AAA", "b": b"BBB"})
    gate = asyncio.Event()
    default = api._dispatch

    async def slow_get_file(params):
        await gate.wait()
        api.handlers.pop("getFile")
        return await default("getFile", params)

    api.handlers["getFile"] = slow_get_file
    api.updates = [
        {"update_id": 1, "message": album_part(1, "a")},
        {"update_id": 2, "message": album_part(2, "b")},
    ]
    tg = await make_side()
    fail_once = [True]
    original_sink = tg._sink

    async def sink(event):
        if fail_once:
            fail_once.pop()
            raise RuntimeError("queue broken")
        await original_sink(event)

    tg._sink = sink
    try:
        await wait_until(lambda: len(api.calls_to("getFile")) == 1)
        await asyncio.sleep(0.1)
        # Download still running: the batch must not be confirmed
        assert offsets(api) == [None]
        gate.set()
        await wait_until(lambda: len(events) == 1)
        # Fetched again (same offset) after the sink failure
        assert offsets(api) == [None, None]
        assert len(events[0].attachments) == 2
        tg.acknowledge(events[0].event_id)
        await wait_until(lambda: 3 in offsets(api))
    finally:
        gate.set()
        await tg.stop()


async def test_transient_download_error_refetches_batch(
    api, events, make_side, monkeypatch
):
    monkeypatch.setattr(telegram_side, "POLL_BACKOFF_MIN", 0.01)
    api.files["p1"] = b"jpeg"
    api.fail("getFile", 502, "Bad Gateway")
    photo = [{"file_id": "p1", "file_unique_id": "u", "width": 1, "height": 1}]
    api.updates = [{"update_id": 1, "message": message(1, photo=photo)}]
    tg = await make_side()
    try:
        await wait_until(lambda: len(events) == 1)
        assert events[0].attachments[0].path.read_bytes() == b"jpeg"
        assert offsets(api) == [None, None]
    finally:
        await tg.stop()


async def test_poison_update_is_skipped(api, events, make_side, monkeypatch, caplog):
    monkeypatch.setattr(telegram_side, "POLL_BACKOFF_MIN", 0.001)
    api.updates = [
        {"update_id": 10, "message": message(1, text="poison")},
        {"update_id": 11, "message": message(2, text="fine")},
    ]
    tg = await make_side()
    attempts = []
    original_sink = tg._sink

    async def sink(event):
        if event.event_id == "telegram:update:10":
            attempts.append(1)
            raise RuntimeError("cannot handle")
        await original_sink(event)

    tg._sink = sink
    try:
        await wait_until(lambda: len(events) == 1)
        assert len(attempts) == telegram_side.MAX_SINK_FAILURES
        assert events[0].text == "fine"
        tg.acknowledge(events[0].event_id)
        await wait_until(lambda: 12 in offsets(api))
    finally:
        await tg.stop()
    assert any("Skipping update 10" in r.getMessage() for r in caplog.records)


async def test_media_dir_and_file_permissions(side, events, api):
    api.files["p1"] = b"jpeg"
    photo = [{"file_id": "p1", "file_unique_id": "u", "width": 1, "height": 1}]
    await feed(side, 1, message=message(1, photo=photo))
    path = events[0].attachments[0].path
    assert side.media_dir.stat().st_mode & 0o777 == 0o700
    assert path.stat().st_mode & 0o777 == 0o600


async def test_download_oserror_is_per_attachment(
    side, events, api, monkeypatch, caplog
):
    api.files.update({"a": b"AAA", "b": b"BBB", "p1": b"jpeg"})
    original = telegram.File.download_to_drive
    failing = {"media/a.bin", "media/p1.bin"}

    async def download(self, custom_path=None, **kwargs):
        if any(self.file_path.endswith(name) for name in failing):
            raise OSError("disk full")
        return await original(self, custom_path, **kwargs)

    monkeypatch.setattr(telegram.File, "download_to_drive", download)
    photo = [{"file_id": "p1", "file_unique_id": "u", "width": 1, "height": 1}]
    await feed(side, 1, message=message(1, caption="c", photo=photo))
    assert events[0].attachments[0].path is None
    # Albums are still emitted, with the failed part as placeholder
    await feed(side, 2, message=album_part(2, "a"))
    await feed(side, 3, message=album_part(3, "b"))
    await asyncio.sleep(0.15)
    paths = [a.path for a in events[1].attachments]
    assert paths[0] is None and paths[1].read_bytes() == b"BBB"
    warnings = [r for r in caplog.records if r.levelname == "WARNING"]
    assert any("disk full" in r.getMessage() for r in warnings)


async def test_file_size_from_get_file_is_checked(side, events, api):
    api.files["big"] = b"x" * 5000  # limit in the fixture is 1000
    doc = {"file_id": "big", "file_unique_id": "bu", "file_name": "b.bin"}
    await feed(side, 1, message=message(1, document=doc))
    att = events[0].attachments[0]
    assert att.path is None and att.size == 5000
    assert list(side.media_dir.iterdir()) == []


async def test_oversized_download_is_discarded(side, events, api):
    api.files["big"] = b"x" * 5000
    api.handlers["getFile"] = lambda params: {
        "file_id": "big",
        "file_unique_id": "bu",
        "file_path": "media/big.bin",
    }
    doc = {"file_id": "big", "file_unique_id": "bu", "file_name": "b.bin"}
    await feed(side, 1, message=message(1, document=doc))
    att = events[0].attachments[0]
    assert att.path is None and att.size == 5000
    assert list(side.media_dir.iterdir()) == []


### Receiving messages


async def test_text_message_with_styles_and_mentions(side, events):
    # Alice is known (she sent a message before), Carol is not
    await feed(side, 1, message=message(1, text="hi"))
    text = "😀 bold @alice @carol Bob link"
    entities = [
        {"type": "bold", "offset": 3, "length": 4},
        {"type": "mention", "offset": 8, "length": 6},
        {"type": "mention", "offset": 15, "length": 6},
        {"type": "text_mention", "offset": 22, "length": 3, "user": BOB},
        {"type": "text_link", "offset": 26, "length": 4, "url": "https://x.org"},
        {"type": "pre", "offset": 0, "length": 2, "language": "py"},
        {"type": "hashtag", "offset": 0, "length": 1},
    ]
    await feed(side, 2, message=message(2, text=text, entities=entities))
    event = events[-1]
    assert isinstance(event, NewMessage)
    assert event.event_id == "telegram:update:2"
    assert event.chat_id == str(CHAT_ID)
    assert event.sender == Sender(Platform.TELEGRAM, "111", "Alice", "alice")
    assert event.source == tg_ref(2)
    assert event.text == text
    assert TextStyle(3, 4, StyleKind.BOLD) in event.styles
    assert TextStyle(26, 4, StyleKind.LINK, "https://x.org") in event.styles
    assert TextStyle(0, 2, StyleKind.CODE_BLOCK, "py") in event.styles
    assert len(event.styles) == 3
    assert [(m.start, m.length, m.user.user_id) for m in event.mentions] == [
        (8, 6, "111"),
        (22, 3, "222"),
    ]
    assert event.mentions[1].user.display_name == "Bob B"


async def test_ignores_bots_and_service_messages(side, events):
    await feed(side, 1, message=message(1, sender=OTHER_BOT, text="bot"))
    await feed(side, 2, message=message(2, sender=BOT_USER, text="self"))
    await feed(side, 3, message=message(3, new_chat_title="New title"))
    await feed(side, 4, message=message(4, new_chat_members=[BOB]))
    assert events == []


async def test_anonymous_admin_is_attributed_to_chat(side, events):
    anon = {"id": 1087968824, "is_bot": True, "first_name": "Group"}
    await feed(side, 1, message=message(1, sender=anon, sender_chat=GROUP, text="x"))
    assert events[0].sender.user_id == str(CHAT_ID)
    assert events[0].sender.display_name == "Family"


async def test_reply_and_caption(side, events, api):
    api.files["p1"] = b"jpegdata"
    reply = message(5, sender=BOB, text="original text")
    data = message(
        6,
        caption="look",
        caption_entities=[{"type": "italic", "offset": 0, "length": 4}],
        photo=[
            {"file_id": "small", "file_unique_id": "s", "width": 90, "height": 90},
            {
                "file_id": "p1",
                "file_unique_id": "big",
                "width": 800,
                "height": 600,
                "file_size": 8,
            },
        ],
        reply_to_message=reply,
    )
    await feed(side, 7, message=data)
    event = events[0]
    assert event.text == "look"
    assert event.styles == [TextStyle(0, 4, StyleKind.ITALIC)]
    assert event.reply_to == tg_ref(5)
    assert event.reply_preview == "original text"
    [att] = event.attachments
    assert att.kind is AttachmentKind.PHOTO
    assert att.path.read_bytes() == b"jpegdata"
    assert att.path.parent == side.media_dir
    assert (att.width, att.height, att.size) == (800, 600, 8)
    assert att.content_type == "image/jpeg"
    assert [c.params["file_id"] for c in api.calls_to("getFile")] == ["p1"]


async def test_reply_preview_for_media_and_topic_root(side, events):
    media_reply = message(
        5,
        sender=BOB,
        voice={
            "file_id": "v",
            "file_unique_id": "v",
            "duration": 3,
            "file_size": 5000,
        },
    )
    await feed(side, 1, message=message(6, text="re", reply_to_message=media_reply))
    assert events[0].reply_preview == "[voice]"
    topic = message(7, forum_topic_created={"name": "T", "icon_color": 1})
    await feed(side, 2, message=message(8, text="in topic", reply_to_message=topic))
    assert events[1].reply_to is None


async def test_oversized_media_is_not_downloaded(side, events, api):
    data = message(
        1,
        document={
            "file_id": "d1",
            "file_unique_id": "d1u",
            "file_name": "../../etc/big.pdf",
            "mime_type": "application/pdf",
            "file_size": 5000,  # limit in the fixture is 1000
        },
    )
    await feed(side, 1, message=data)
    [att] = events[0].attachments
    assert att.path is None
    assert att.size == 5000
    assert att.filename == "big.pdf"
    assert api.calls_to("getFile") == []


async def test_failed_download_gives_placeholder(side, events, api):
    api.fail("getFile", 400, "Bad Request: file is too big")
    data = message(
        1,
        video={
            "file_id": "v1",
            "file_unique_id": "v1u",
            "width": 1,
            "height": 1,
            "duration": 7,
            "mime_type": "video/mp4",
        },
    )
    await feed(side, 1, message=data)
    [att] = events[0].attachments
    assert att.path is None
    assert att.kind is AttachmentKind.VIDEO
    assert att.duration == 7


@pytest.mark.parametrize(
    "field, payload, kind",
    [
        ("voice", {"duration": 2, "mime_type": "audio/ogg"}, AttachmentKind.VOICE),
        ("audio", {"duration": 2, "file_name": "a.mp3"}, AttachmentKind.AUDIO),
        ("video_note", {"duration": 2, "length": 240}, AttachmentKind.VIDEO_NOTE),
    ],
)
async def test_media_kinds(side, events, api, field, payload, kind):
    api.files["f"] = b"data"
    media = {"file_id": "f", "file_unique_id": "fu", "file_size": 4, **payload}
    await feed(side, 1, message=message(1, **{field: media}))
    [att] = events[0].attachments
    assert att.kind is kind
    assert att.path.read_bytes() == b"data"
    assert att.duration == 2


async def test_animation_wins_over_document(side, events, api):
    api.files["g"] = b"gif"
    anim = {
        "file_id": "g",
        "file_unique_id": "gu",
        "width": 1,
        "height": 1,
        "duration": 1,
        "mime_type": "video/mp4",
        "file_size": 3,
    }
    await feed(side, 1, message=message(1, animation=anim, document=anim))
    assert events[0].attachments[0].kind is AttachmentKind.ANIMATION


async def test_stickers(side, events, api):
    api.files.update({"st": b"webp", "th": b"thumb", "an": b"tgs"})
    base = {"width": 512, "height": 512, "type": "regular", "emoji": "😺"}
    static = {
        **base,
        "file_id": "st",
        "file_unique_id": "stu",
        "is_animated": False,
        "is_video": False,
        "file_size": 4,
    }
    animated_thumb = {
        **base,
        "file_id": "x",
        "file_unique_id": "xu",
        "is_animated": True,
        "is_video": False,
        "thumbnail": {
            "file_id": "th",
            "file_unique_id": "thu",
            "width": 128,
            "height": 128,
            "file_size": 5,
        },
    }
    animated = {
        **base,
        "file_id": "an",
        "file_unique_id": "anu",
        "is_animated": True,
        "is_video": False,
        "file_size": 3,
    }
    for update_id, sticker in enumerate([static, animated_thumb, animated], 1):
        await feed(side, update_id, message=message(update_id, sticker=sticker))
    atts = [e.attachments[0] for e in events]
    assert all(a.kind is AttachmentKind.STICKER and a.emoji == "😺" for a in atts)
    assert atts[0].content_type == "image/webp"
    assert atts[0].path.read_bytes() == b"webp"
    assert atts[1].path.read_bytes() == b"thumb"
    assert atts[1].width == 128
    assert atts[2].content_type == "application/x-tgsticker"
    assert atts[2].filename == "sticker.tgs"


async def test_location_venue_contact_poll(side, events):
    await feed(side, 1, message=message(1, location={"latitude": 1.5, "longitude": 2}))
    await feed(
        side,
        2,
        message=message(
            2,
            venue={
                "location": {"latitude": 3, "longitude": 4},
                "title": "Cafe",
                "address": "Main St 1",
            },
            location={"latitude": 3, "longitude": 4},
        ),
    )
    await feed(
        side,
        3,
        message=message(
            3,
            contact={
                "phone_number": "+491",
                "first_name": "Carol",
                "last_name": "C",
                "vcard": "BEGIN:VCARD",
            },
        ),
    )
    await feed(
        side,
        4,
        message=message(
            4,
            poll={
                "id": "p",
                "question": "Lunch?",
                "total_voter_count": 0,
                "is_closed": False,
                "is_anonymous": True,
                "type": "regular",
                "allows_multiple_answers": True,
                "allows_revoting": True,
                "members_only": False,
                "options": [
                    {"text": "Yes", "voter_count": 0, "persistent_id": "1"},
                    {"text": "No", "voter_count": 0, "persistent_id": "2"},
                ],
            },
        ),
    )
    assert events[0].location.latitude == 1.5
    assert (events[1].location.title, events[1].location.address) == (
        "Cafe",
        "Main St 1",
    )
    assert events[2].contact.name == "Carol C"
    assert events[2].contact.phone_number == "+491"
    assert events[3].poll.question == "Lunch?"
    assert events[3].poll.options == ("Yes", "No")
    assert events[3].poll.multiple_answers is True


async def test_edit(side, events):
    edited = message(
        9,
        text="fixed",
        edit_date=1_700_000_100,
        entities=[{"type": "bold", "offset": 0, "length": 5}],
    )
    await feed(side, 1, edited_message=edited)
    caption_edit = message(10, caption="new caption", edit_date=1_700_000_100)
    await feed(side, 2, edited_message=caption_edit)
    live_location = message(
        11, location={"latitude": 1, "longitude": 1}, edit_date=1_700_000_100
    )
    await feed(side, 3, edited_message=live_location)
    assert len(events) == 2
    assert isinstance(events[0], EditMessage)
    assert events[0].target == tg_ref(9)
    assert events[0].text == "fixed"
    assert events[0].styles == [TextStyle(0, 5, StyleKind.BOLD)]
    assert events[1].text == "new caption"


async def test_reaction_diff(side, events):
    def emoji(e):
        return {"type": "emoji", "emoji": e}

    await feed(
        side,
        1,
        message_reaction={
            "chat": GROUP,
            "message_id": 5,
            "user": BOB,
            "date": 1_700_000_000,
            "old_reaction": [
                emoji("👍"),
                {"type": "custom_emoji", "custom_emoji_id": "1"},
            ],
            "new_reaction": [emoji("❤"), emoji("🔥")],
        },
    )
    assert all(isinstance(e, Reaction) for e in events)
    assert [(e.emoji, e.remove) for e in events] == [
        ("👍", True),
        ("❤", False),
        ("🔥", False),
    ]
    assert events[0].target == tg_ref(5)
    assert events[0].sender.user_id == "222"
    assert len({e.event_id for e in events}) == 3
    assert all(e.event_id.startswith("telegram:update:1:") for e in events)


async def test_reaction_from_bot_ignored(side, events):
    await feed(
        side,
        1,
        message_reaction={
            "chat": GROUP,
            "message_id": 5,
            "user": BOT_USER,
            "date": 1_700_000_000,
            "old_reaction": [],
            "new_reaction": [{"type": "emoji", "emoji": "👍"}],
        },
    )
    assert events == []


async def test_chat_migration(side, events):
    new_id = -1009999
    await feed(side, 1, message=message(1, migrate_to_chat_id=new_id))
    await feed(side, 2, message=message(2, migrate_from_chat_id=CHAT_ID))
    [event] = events
    assert isinstance(event, ChatMigrated)
    assert (event.old_chat_id, event.new_chat_id) == (str(CHAT_ID), str(new_id))


### The /delete command


def admin_member(user: dict, can_delete: bool = True) -> dict:
    """Return the JSON of an admin chat member."""
    return {
        "status": "administrator",
        "user": user,
        "can_be_edited": False,
        "is_anonymous": False,
        "can_manage_chat": True,
        "can_delete_messages": can_delete,
        "can_manage_video_chats": False,
        "can_restrict_members": False,
        "can_promote_members": False,
        "can_change_info": False,
        "can_invite_users": True,
        "can_post_stories": False,
        "can_edit_stories": False,
        "can_delete_stories": False,
    }


def delete_command(
    message_id: int = 6, sender: dict | None = ALICE, text: str = "/delete", **fields
) -> dict:
    """Return a `/delete` command replying to Alice's message 5."""
    fields.setdefault("reply_to_message", message(5, sender=ALICE, text="oops"))
    return message(message_id, sender=sender, text=text, **fields)


def deleted_ids(api: FakeBotApi) -> list[int]:
    """Return the IDs of the messages the bot deleted, in order."""
    return [int(c.params["message_id"]) for c in api.calls_to("deleteMessage")]


async def test_delete_own_message(side, events, api):
    """The sender deletes their message everywhere; nothing is forwarded."""
    await feed(side, 7, message=delete_command())
    [event] = events
    assert isinstance(event, DeleteMessage)
    assert event.event_id == "telegram:update:7"
    assert event.target == tg_ref(5)
    assert event.sender.user_id == "111"
    assert deleted_ids(api) == [6]
    assert api.calls_to("getChatAdministrators") == []


@pytest.mark.parametrize(
    "text", ["/delete@bridge_bot", "/DELETE", "/delete please", "/delete@Bridge_Bot"]
)
async def test_delete_command_variants(side, events, api, text):
    await feed(side, 7, message=delete_command(text=text))
    assert [type(e) for e in events] == [DeleteMessage]


@pytest.mark.parametrize("text", ["/delete@other_bot", "/deleted", "x /delete"])
async def test_other_commands_are_forwarded(side, events, api, text):
    await feed(side, 7, message=delete_command(text=text))
    [event] = events
    assert isinstance(event, NewMessage)
    assert event.text == text
    assert deleted_ids(api) == []


async def test_forwarded_delete_text_is_forwarded(side, events, api):
    origin = {"type": "user", "date": 1_700_000_000, "sender_user": BOB}
    await feed(side, 7, message=delete_command(forward_origin=origin))
    [event] = events
    assert isinstance(event, NewMessage)
    assert deleted_ids(api) == []


CHANNEL = {"id": -1009876, "type": "channel", "title": "News"}
ANON = {"id": 1087968824, "is_bot": True, "first_name": "Group"}


async def test_delete_of_channel_post(side, events, api):
    """A channel may delete its own posts; others need admin rights."""
    post = message(5, sender=ANON, sender_chat=CHANNEL, text="post")
    await feed(
        side,
        7,
        message=delete_command(sender=ANON, sender_chat=CHANNEL, reply_to_message=post),
    )
    assert [type(e) for e in events] == [DeleteMessage]
    other = {"id": -1005555, "type": "channel", "title": "Other"}
    await feed(
        side,
        8,
        message=delete_command(sender=ANON, sender_chat=other, reply_to_message=post),
    )
    await feed(side, 9, message=delete_command(sender=BOB, reply_to_message=post))
    assert [type(e) for e in events] == [DeleteMessage]
    assert deleted_ids(api) == [6]


async def test_album_is_flushed_before_delete(side, events, api):
    """A pending album is forwarded before the deletion."""
    api.files["a"] = b"x"
    await feed(side, 1, message=album_part(10, "a"))
    await feed(side, 2, message=delete_command(text="/delete"))
    assert [type(e) for e in events] == [NewMessage, DeleteMessage]


async def test_delete_not_done_on_telegram_if_sink_fails(api, tmp_path):
    """If the event cannot be delivered, nothing is deleted on Telegram."""

    async def sink(event: BridgeEvent) -> None:
        raise RuntimeError("queue broken")

    tg = TelegramSide(
        "",
        TelegramSettings(album_delay=0.05),
        tmp_path / "media",
        max_download_size=1000,
        bot=api.make_bot(),
    )
    await tg.start(sink)
    try:
        with pytest.raises(Exception, match="Failed to deliver"):
            await feed(tg, 7, message=delete_command())
    finally:
        await tg.stop()
    assert deleted_ids(api) == []


async def test_delete_by_other_member_is_refused(side, events, api, caplog):
    """A member may not delete someone else's message."""
    with caplog.at_level(logging.INFO):
        await feed(side, 7, message=delete_command(sender=BOB))
    assert events == []
    assert deleted_ids(api) == []
    assert len(api.calls_to("getChatAdministrators")) == 1
    assert "Refusing /delete" in caplog.text


async def test_delete_by_admin(side, events, api):
    api.handlers["getChatAdministrators"] = lambda params: [admin_member(BOB)]
    await feed(side, 7, message=delete_command(sender=BOB))
    assert [type(e) for e in events] == [DeleteMessage]
    assert deleted_ids(api) == [6]


async def test_delete_by_admin_without_delete_right_is_refused(side, events, api):
    api.handlers["getChatAdministrators"] = lambda params: [
        admin_member(BOB, can_delete=False)
    ]
    await feed(side, 7, message=delete_command(sender=BOB))
    assert events == []
    assert deleted_ids(api) == []


async def test_delete_by_owner(side, events, api):
    api.handlers["getChatAdministrators"] = lambda params: [
        {"status": "creator", "user": BOB, "is_anonymous": False}
    ]
    await feed(side, 7, message=delete_command(sender=BOB))
    assert [type(e) for e in events] == [DeleteMessage]


async def test_delete_by_anonymous_admin(side, events, api):
    anon = {"id": 1087968824, "is_bot": True, "first_name": "Group"}
    await feed(side, 7, message=delete_command(sender=anon, sender_chat=GROUP))
    [event] = events
    assert event.sender.user_id == str(CHAT_ID)
    assert deleted_ids(api) == [6]


async def test_delete_rights_check_failure_refuses(side, events, api):
    api.fail("getChatAdministrators", 400, "Bad Request: chat not found")
    await feed(side, 7, message=delete_command(sender=BOB))
    assert events == []
    assert deleted_ids(api) == []


async def test_delete_rights_check_transient_error_is_raised(side, events, api):
    """A network problem makes the batch retry instead of refusing."""
    api.fail("getChatAdministrators", 502, "Bad Gateway")
    with pytest.raises(TransientError):
        await feed(side, 7, message=delete_command(sender=BOB))
    assert events == []


async def test_delete_without_reply_or_of_bot_messages_is_ignored(side, events, api):
    await feed(side, 7, message=message(6, text="/delete"))
    bridge_message = message(5, sender=BOT_USER, text="Bob: hi")
    await feed(side, 8, message=delete_command(reply_to_message=bridge_message))
    topic_root = message(5, forum_topic_created={"name": "T", "icon_color": 1})
    await feed(side, 9, message=delete_command(reply_to_message=topic_root))
    assert events == []
    assert deleted_ids(api) == []


async def test_delete_in_unbridged_chat_is_ignored(side, events, api):
    """Nobody can use the bot to delete messages in other groups."""
    side.chat_filter = lambda chat_id: False
    await feed(side, 7, message=delete_command())
    assert events == []
    assert deleted_ids(api) == []


async def test_admin_list_is_cached(side, events, api):
    """A flood of /delete commands costs one admin lookup per chat."""
    for update_id in range(7, 12):
        await feed(side, update_id, message=delete_command(update_id + 10, sender=BOB))
    assert events == []
    assert len(api.calls_to("getChatAdministrators")) == 1


async def test_rights_check_gives_up_after_repeated_transient_errors(
    side, events, api, caplog
):
    """A persistent transient error refuses the command instead of looping."""
    for _ in range(telegram_side.MAX_SINK_FAILURES):
        api.fail("getChatAdministrators", 502, "Bad Gateway")
    for _ in range(telegram_side.MAX_SINK_FAILURES - 1):
        with pytest.raises(TransientError):
            await feed(side, 7, message=delete_command(sender=BOB))
    with caplog.at_level(logging.WARNING):
        await feed(side, 7, message=delete_command(sender=BOB))
    assert events == []
    assert "giving up" in caplog.text


async def test_delete_of_automatic_forward_is_refused(side, events, api):
    """Comments in a discussion group implicitly reply to the channel post."""
    post = message(
        5, sender=ANON, sender_chat=CHANNEL, is_automatic_forward=True, text="post"
    )
    api.handlers["getChatAdministrators"] = lambda params: [admin_member(BOB)]
    await feed(side, 7, message=delete_command(sender=BOB, reply_to_message=post))
    assert events == []
    assert deleted_ids(api) == []


async def test_edited_delete_is_not_a_command(side, events, api):
    await feed(side, 7, edited_message=delete_command(edit_date=1_700_000_100))
    [event] = events
    assert isinstance(event, EditMessage)
    assert deleted_ids(api) == []


async def test_redelivered_delete_keeps_its_event_id(side, events, api):
    """A batch redelivery emits the same event, which the core de-duplicates."""
    await feed(side, 7, message=delete_command())
    await feed(side, 7, message=delete_command())
    assert [e.event_id for e in events] == ["telegram:update:7"] * 2


async def test_delete_on_telegram_is_best_effort(side, events, api, caplog):
    """A failing deletion of the command is logged; Signal still gets it."""
    api.fail("deleteMessage", 400, "Bad Request: message can't be deleted")
    with caplog.at_level(logging.WARNING):
        await feed(side, 7, message=delete_command())
    assert [type(e) for e in events] == [DeleteMessage]
    assert deleted_ids(api) == [6]
    assert "Could not delete the /delete command 6" in caplog.text


async def test_my_chat_member_produces_no_event(side, events):
    member = {"status": "member", "user": BOT_USER}
    await feed(
        side,
        1,
        my_chat_member={
            "chat": GROUP,
            "from": ALICE,
            "date": 1_700_000_000,
            "old_chat_member": {"status": "left", "user": BOT_USER},
            "new_chat_member": member,
        },
    )
    assert events == []


def album_part(message_id: int, file_id: str, **fields: Any) -> dict:
    """Return one photo message of an album."""
    return message(
        message_id,
        media_group_id="g1",
        photo=[
            {
                "file_id": file_id,
                "file_unique_id": f"u{file_id}",
                "width": 10,
                "height": 10,
                "file_size": 3,
            }
        ],
        **fields,
    )


async def test_album_is_emitted_as_one_message(side, events, api):
    api.files.update({"a": b"AAA", "b": b"BBB", "c": b"CCC"})
    await feed(side, 20, message=album_part(1, "a"))
    await feed(side, 21, message=album_part(2, "b", caption="album"))
    await feed(side, 22, message=album_part(3, "c"))
    assert events == []
    await asyncio.sleep(0.2)
    [event] = events
    assert event.event_id == "telegram:update:20"
    assert event.source == tg_ref(1)
    assert event.extra_sources == [tg_ref(2), tg_ref(3)]
    assert event.text == "album"
    assert [a.path.read_bytes() for a in event.attachments] == [b"AAA", b"BBB", b"CCC"]


async def test_album_flushed_before_next_message(side, events, api):
    api.files.update({"a": b"AAA", "b": b"BBB"})
    await feed(side, 20, message=album_part(1, "a"))
    await feed(side, 21, message=album_part(2, "b"))
    await feed(side, 22, message=message(3, text="after"))
    assert [len(e.attachments) for e in events] == [2, 0]
    await asyncio.sleep(0.1)
    assert len(events) == 2


async def test_album_dropped_on_stop(api, events, tmp_path):
    api.files["a"] = b"AAA"

    async def sink(event):
        events.append(event)

    tg = TelegramSide(
        "",
        TelegramSettings(album_delay=30),
        tmp_path,
        max_download_size=100,
        bot=api.make_bot(),
    )
    await tg.start(sink)
    await feed(tg, 1, message=album_part(1, "a"))
    await tg.stop()
    # Not forwarded: the update was not confirmed and will be redelivered
    assert events == []


### Sending


async def test_send_text_with_entities_and_reply(side, api):
    message_out = OutgoingMessage(
        text="Bob: hi Alice",
        styles=[TextStyle(0, 4, StyleKind.BOLD)],
        mentions=[Mention(8, 5, Sender(Platform.TELEGRAM, "111", "Alice"))],
        reply_to=tg_ref(5),
    )
    refs = await side.send_message(str(CHAT_ID), message_out)
    [call] = api.calls_to("sendMessage")
    assert call.params["text"] == "Bob: hi Alice"
    assert call.params["entities"] == [
        {"type": "bold", "offset": 0, "length": 4},
        {
            "type": "text_mention",
            "offset": 8,
            "length": 5,
            "user": {"id": 111, "first_name": "Alice", "is_bot": False},
        },
    ]
    assert call.params["reply_parameters"] == {
        "message_id": 5,
        "allow_sending_without_reply": True,
    }
    assert refs == [tg_ref(1001)]


async def test_send_long_text_is_split(side, api):
    text = ("word " * 1000).strip()  # 4999 chars
    refs = await side.send_message(
        str(CHAT_ID), OutgoingMessage(text=text, reply_to=tg_ref(5))
    )
    calls = api.calls_to("sendMessage")
    assert len(calls) == 2 == len(refs)
    assert "".join(c.params["text"] for c in calls) == text
    assert "reply_parameters" in calls[0].params
    assert "reply_parameters" not in calls[1].params


def attachment(tmp_path: Path, kind: AttachmentKind, name: str) -> Attachment:
    """Return an attachment backed by a small file."""
    path = tmp_path / name
    path.write_bytes(b"x" * 10)
    return Attachment(kind=kind, path=path, filename=name)


async def test_send_single_photo_with_caption(side, api, tmp_path):
    photo = attachment(tmp_path, AttachmentKind.PHOTO, "p.jpg")
    refs = await side.send_message(
        str(CHAT_ID),
        OutgoingMessage(
            text="cap", styles=[TextStyle(0, 3, StyleKind.ITALIC)], attachments=[photo]
        ),
    )
    [call] = api.calls_to("sendPhoto")
    assert call.params["caption"] == "cap"
    assert call.params["caption_entities"][0]["type"] == "italic"
    assert call.files == ["photo"]
    assert len(refs) == 1
    assert api.calls_to("sendMessage") == []


async def test_long_caption_is_sent_separately(side, api, tmp_path):
    doc = attachment(tmp_path, AttachmentKind.DOCUMENT, "d.pdf")
    refs = await side.send_message(
        str(CHAT_ID), OutgoingMessage(text="x" * 1100, attachments=[doc])
    )
    [doc_call] = api.calls_to("sendDocument")
    assert "caption" not in doc_call.params
    [text_call] = api.calls_to("sendMessage")
    assert text_call.params["text"] == "x" * 1100
    # Media first, text right after; the text ref is returned first
    assert [c.method for c in api.calls[-2:]] == ["sendDocument", "sendMessage"]
    assert refs == [tg_ref(1002), tg_ref(1001)]


async def test_text_ref_first_when_caption_not_on_first_unit(side, api, tmp_path):
    atts = [
        attachment(tmp_path, AttachmentKind.STICKER, "s.webp"),
        attachment(tmp_path, AttachmentKind.PHOTO, "p.jpg"),
        attachment(tmp_path, AttachmentKind.VOICE, "v.ogg"),
    ]
    refs = await side.send_message(
        str(CHAT_ID), OutgoingMessage(text="cap", attachments=atts)
    )
    assert [c.method for c in api.calls if c.method.startswith("send")] == [
        "sendSticker",
        "sendPhoto",
        "sendVoice",
    ]
    assert api.calls_to("sendPhoto")[0].params["caption"] == "cap"
    assert refs == [tg_ref(1002), tg_ref(1001), tg_ref(1003)]


async def test_long_text_split_at_lines_refs_in_order(side, api):
    text = "a" * 3000 + "\n" + "b" * 3000
    refs = await side.send_message(
        str(CHAT_ID),
        OutgoingMessage(text=text, styles=[TextStyle(2990, 20, StyleKind.BOLD)]),
    )
    first, second = api.calls_to("sendMessage")
    assert first.params["text"] == "a" * 3000 + "\n"
    assert second.params["text"] == "b" * 3000
    assert first.params["entities"] == [{"type": "bold", "offset": 2990, "length": 11}]
    assert second.params["entities"] == [{"type": "bold", "offset": 0, "length": 9}]
    assert refs == [tg_ref(1001), tg_ref(1002)]


async def test_entity_error_falls_back_to_plain_text(side, api, tmp_path):
    styled = OutgoingMessage(text="hi", styles=[TextStyle(0, 2, StyleKind.BOLD)])
    api.fail("sendMessage", 400, "Bad Request: can't parse entities: bad offset")
    refs = await side.send_message(str(CHAT_ID), styled)
    first, retry = api.calls_to("sendMessage")
    assert "entities" in first.params
    assert "entities" not in retry.params
    assert retry.params["text"] == "hi"
    assert len(refs) == 1

    # Captions fall back as well
    photo = attachment(tmp_path, AttachmentKind.PHOTO, "p.jpg")
    api.fail("sendPhoto", 400, "Bad Request: can't parse entities: bad offset")
    await side.send_message(
        str(CHAT_ID),
        OutgoingMessage(text="hi", styles=styled.styles, attachments=[photo]),
    )
    first, retry = api.calls_to("sendPhoto")
    assert "caption_entities" in first.params
    assert retry.params["caption"] == "hi"
    assert "caption_entities" not in retry.params


async def test_entity_error_twice_is_permanent(side, api):
    styled = OutgoingMessage(text="hi", styles=[TextStyle(0, 2, StyleKind.BOLD)])
    api.fail("sendMessage", 400, "Bad Request: can't parse entities: x")
    api.fail("sendMessage", 400, "Bad Request: can't parse entities: x")
    with pytest.raises(PermanentError):
        await side.send_message(str(CHAT_ID), styled)
    assert len(api.calls_to("sendMessage")) == 2
    # Without entities there is nothing to fall back to
    api.fail("sendMessage", 400, "Bad Request: can't parse entities: x")
    with pytest.raises(PermanentError):
        await side.send_message(str(CHAT_ID), OutgoingMessage(text="x"))
    assert len(api.calls_to("sendMessage")) == 3


@pytest.mark.parametrize(
    "kind, name, method",
    [
        (AttachmentKind.VIDEO, "v.mp4", "sendVideo"),
        (AttachmentKind.ANIMATION, "a.mp4", "sendAnimation"),
        (AttachmentKind.AUDIO, "a.mp3", "sendAudio"),
        (AttachmentKind.VOICE, "v.ogg", "sendVoice"),
        (AttachmentKind.VIDEO_NOTE, "n.mp4", "sendVideoNote"),
        (AttachmentKind.STICKER, "s.webp", "sendSticker"),
        (AttachmentKind.STICKER, "s.png", "sendPhoto"),
        (AttachmentKind.DOCUMENT, "d.txt", "sendDocument"),
    ],
)
async def test_send_single_attachment_methods(side, api, tmp_path, kind, name, method):
    att = attachment(tmp_path, kind, name)
    await side.send_message(str(CHAT_ID), OutgoingMessage(text="t", attachments=[att]))
    [call] = api.calls_to(method)
    if kind in (AttachmentKind.VIDEO_NOTE, AttachmentKind.STICKER):
        # no captions possible -> separate text message
        assert "caption" not in call.params
        assert len(api.calls_to("sendMessage")) == 1
    else:
        assert call.params["caption"] == "t"


async def test_send_media_groups(side, api, tmp_path):
    atts = [
        attachment(tmp_path, AttachmentKind.PHOTO, "1.jpg"),
        attachment(tmp_path, AttachmentKind.DOCUMENT, "2.pdf"),
        attachment(tmp_path, AttachmentKind.VIDEO, "3.mp4"),
        attachment(tmp_path, AttachmentKind.DOCUMENT, "4.pdf"),
        attachment(tmp_path, AttachmentKind.VOICE, "5.ogg"),
        Attachment(kind=AttachmentKind.PHOTO, path=None, filename="big.jpg"),
    ]
    refs = await side.send_message(
        str(CHAT_ID),
        OutgoingMessage(text="album", attachments=atts, reply_to=tg_ref(5)),
    )
    groups = api.calls_to("sendMediaGroup")
    assert len(groups) == 2
    visual, docs = groups
    assert [m["type"] for m in visual.params["media"]] == ["photo", "video"]
    assert visual.params["media"][0]["caption"] == "album"
    assert "reply_parameters" in visual.params
    assert [m["type"] for m in docs.params["media"]] == ["document", "document"]
    assert "reply_parameters" not in docs.params
    assert len(api.calls_to("sendVoice")) == 1
    assert api.calls_to("sendMessage") == []
    assert len(refs) == 5


async def test_send_nothing_is_an_error(side):
    with pytest.raises(PermanentError):
        await side.send_message(str(CHAT_ID), OutgoingMessage())
    with pytest.raises(PermanentError):
        await side.send_message("not-a-chat", OutgoingMessage(text="x"))


@pytest.mark.parametrize(
    "code, description, parameters, error, retry_after",
    [
        (429, "Too Many Requests", {"retry_after": 7}, TransientError, 7.0),
        (502, "Bad Gateway", None, TransientError, None),
        (500, "Internal Server Error", None, TransientError, None),
        (400, "Bad Request: message text is empty", None, PermanentError, None),
    ],
)
async def test_error_mapping(
    side, api, code, description, parameters, error, retry_after
):
    api.fail("sendMessage", code, description, parameters)
    with pytest.raises(error) as info:
        await side.send_message(str(CHAT_ID), OutgoingMessage(text="x"))
    if error is TransientError:
        assert info.value.retry_after == retry_after
    else:
        assert not str(info.value).startswith(CHAT_UNAVAILABLE)


@pytest.mark.parametrize(
    "code, description, parameters",
    [
        (400, "Bad Request: chat not found", None),
        (403, "Forbidden: bot was kicked from the supergroup chat", None),
        (403, "Forbidden: bot is not a member of the group chat", None),
        (403, "Forbidden: bot can't initiate conversation with a user", None),
        (400, "Bad Request: have no rights to send a message", None),
        (400, "Bad Request: not enough rights to send text messages to the chat", None),
    ],
)
async def test_chat_level_errors(side, api, code, description, parameters):
    api.fail("sendMessage", code, description, parameters)
    with pytest.raises(PermanentError) as info:
        await side.send_message(str(CHAT_ID), OutgoingMessage(text="x"))
    assert str(info.value).startswith(CHAT_UNAVAILABLE)


async def test_network_failure_is_transient(side, api):
    def boom(params):
        raise OSError("connection reset")

    api.handlers["sendMessage"] = boom
    with pytest.raises(TransientError):
        await side.send_message(str(CHAT_ID), OutgoingMessage(text="x"))


async def test_edit_text_and_caption(side, api):
    out = OutgoingMessage(text="new", styles=[TextStyle(0, 3, StyleKind.BOLD)])
    await side.edit_message(tg_ref(5), out)
    [call] = api.calls_to("editMessageText")
    assert call.params["text"] == "new"
    assert call.params["entities"][0]["type"] == "bold"

    api.fail(
        "editMessageText", 400, "Bad Request: there is no text in the message to edit"
    )
    await side.edit_message(tg_ref(6), out)
    [caption_call] = api.calls_to("editMessageCaption")
    assert caption_call.params["caption"] == "new"
    assert caption_call.params["message_id"] == 6

    api.fail("editMessageText", 400, "Bad Request: message is not modified")
    await side.edit_message(tg_ref(7), out)

    api.fail("editMessageText", 400, "Bad Request: message to edit not found")
    with pytest.raises(PermanentError):
        await side.edit_message(tg_ref(8), out)


async def test_edit_too_long_is_cut_with_warning(side, api, caplog):
    await side.edit_message(tg_ref(5), OutgoingMessage(text="y" * 5000))
    [call] = api.calls_to("editMessageText")
    assert call.params["text"] == "y" * 4096
    assert any(r.levelname == "WARNING" for r in caplog.records)

    caplog.clear()
    api.fail("editMessageText", 400, "Bad Request: there is no text in the message")
    await side.edit_message(tg_ref(6), OutgoingMessage(text="z" * 2000))
    [call] = api.calls_to("editMessageCaption")
    assert call.params["caption"] == "z" * 1024
    assert any(r.levelname == "WARNING" for r in caplog.records)


async def test_edit_entity_fallback(side, api):
    out = OutgoingMessage(text="new", styles=[TextStyle(0, 3, StyleKind.BOLD)])
    api.fail("editMessageText", 400, "Bad Request: can't parse entities: x")
    await side.edit_message(tg_ref(5), out)
    first, retry = api.calls_to("editMessageText")
    assert "entities" in first.params and "entities" not in retry.params


async def test_delete(side, api):
    await side.delete_message(tg_ref(5))
    [call] = api.calls_to("deleteMessage")
    assert call.params == {"chat_id": CHAT_ID, "message_id": 5}
    with pytest.raises(PermanentError):
        await side.delete_message(MessageRef(Platform.SIGNAL, "g", "1", "a"))


async def test_delete_of_missing_message_succeeds(side, api):
    api.fail("deleteMessage", 400, "Bad Request: message to delete not found")
    await side.delete_message(tg_ref(5))
    api.fail("deleteMessage", 400, "Bad Request: message can't be deleted")
    with pytest.raises(PermanentError):
        await side.delete_message(tg_ref(6))


async def test_chat_migrated_on_send(side, api):
    api.fail(
        "sendMessage",
        400,
        "Bad Request: group chat was upgraded to a supergroup chat",
        {"migrate_to_chat_id": -1009},
    )
    with pytest.raises(ChatMigratedError) as info:
        await side.send_message(str(CHAT_ID), OutgoingMessage(text="x"))
    assert info.value.new_chat_id == "-1009"
    assert not str(info.value).startswith(CHAT_UNAVAILABLE)


async def test_media_not_allowed_falls_back_to_text(side, api, tmp_path):
    photo = attachment(tmp_path, AttachmentKind.PHOTO, "p.jpg")
    api.fail(
        "sendPhoto", 400, "Bad Request: not enough rights to send photos to the chat"
    )
    out = OutgoingMessage(
        text="Bob: look",
        styles=[TextStyle(0, 4, StyleKind.BOLD)],
        attachments=[photo],
        reply_to=tg_ref(5),
    )
    refs = await side.send_message(str(CHAT_ID), out)
    [call] = api.calls_to("sendMessage")
    assert call.params["text"] == "Bob: look\n[media not allowed in this chat: p.jpg]"
    assert call.params["entities"] == [{"type": "bold", "offset": 0, "length": 4}]
    assert call.params["reply_parameters"]["message_id"] == 5
    assert len(refs) == 1


async def test_media_not_allowed_after_partial_send_is_permanent(side, api, tmp_path):
    atts = [
        attachment(tmp_path, AttachmentKind.DOCUMENT, "d.pdf"),
        attachment(tmp_path, AttachmentKind.STICKER, "s.webp"),
    ]
    api.fail("sendSticker", 400, "Bad Request: not enough rights to send stickers")
    with pytest.raises(PermanentError) as info:
        await side.send_message(str(CHAT_ID), OutgoingMessage(attachments=atts))
    assert not str(info.value).startswith(CHAT_UNAVAILABLE)
    assert api.calls_to("sendMessage") == []


async def test_invalid_token_is_not_leaked(side, api, caplog):
    token = "123456:TEST-TOKEN"
    api.fail("sendMessage", 401, f"Unauthorized: invalid token {token}")
    with pytest.raises(PermanentError) as info:
        await side.send_message(str(CHAT_ID), OutgoingMessage(text="x"))
    assert token not in str(info.value)
    assert info.value.__cause__ is None
    assert info.value.__suppress_context__
    api.fail("getMe", 401, f"Unauthorized: invalid token {token}")
    status = await side.health()
    assert not status.ok and token not in status.detail
    assert token not in caplog.text


async def test_stop_receiving_keeps_sending(api, events, make_side):
    api.updates = [{"update_id": 10, "message": message(1, text="first")}]
    tg = await make_side()
    try:
        await wait_until(lambda: len(events) == 1)
        await tg.stop_receiving()
        polls = len(api.calls_to("getUpdates"))
        await asyncio.sleep(0.05)
        assert len(api.calls_to("getUpdates")) == polls
        assert all(offset is None for offset in offsets(api))
        refs = await tg.send_message(str(CHAT_ID), OutgoingMessage(text="still"))
        assert len(refs) == 1
        assert (await tg.health()).ok
        await tg.stop_receiving()  # idempotent
    finally:
        await tg.stop()
    await tg.stop()  # idempotent


async def test_fake_chat_defaults(idle_side):
    info = await idle_side.check_chat(CHAT_ID)
    assert info["can_send_messages"] is True


async def test_send_reaction(side, api):
    assert await side.send_reaction(tg_ref(5), "❤️", sender_id="u1") is True
    [call] = api.calls_to("setMessageReaction")
    assert call.params["reaction"] == [{"type": "emoji", "emoji": "❤"}]
    # Same reaction again: no-op
    assert await side.send_reaction(tg_ref(5), "❤", sender_id="u1") is True
    # Another reaction is already native -> core emulates
    assert await side.send_reaction(tg_ref(5), "👍", sender_id="u2") is False
    assert await side.send_reaction(tg_ref(5), "👍", sender_id="u1") is False
    # Not in the allowed set -> core emulates
    assert await side.send_reaction(tg_ref(6), "🫠", sender_id="u1") is False
    assert len(api.calls_to("setMessageReaction")) == 1
    # Removal by another user or of another emoji does not clear
    assert await side.send_reaction(tg_ref(5), "❤", True, sender_id="u2") is False
    assert await side.send_reaction(tg_ref(5), "👍", True, sender_id="u1") is False
    assert len(api.calls_to("setMessageReaction")) == 1
    assert await side.send_reaction(tg_ref(5), "❤️", True, sender_id="u1") is True
    assert api.calls_to("setMessageReaction")[-1].params["reaction"] == []
    # Now another user's reaction can become native
    assert await side.send_reaction(tg_ref(5), "👍", sender_id="u2") is True
    # Chat does not allow this reaction -> emulate
    api.fail("setMessageReaction", 400, "Bad Request: REACTION_INVALID")
    assert await side.send_reaction(tg_ref(7), "👍", sender_id="u1") is False


async def test_untracked_reaction_removal_is_left_alone(side, api, caplog):
    caplog.set_level("DEBUG")
    assert await side.send_reaction(tg_ref(9), "👍", True, sender_id="u1") is True
    assert api.calls_to("setMessageReaction") == []
    assert any("not clearing" in r.getMessage() for r in caplog.records)


async def test_reaction_tracking_is_bounded(side, monkeypatch):
    monkeypatch.setattr(telegram_side, "_REACTION_MEMORY", 3)
    for message_id in range(5):
        await side.send_reaction(tg_ref(message_id), "👍", sender_id="u")
    assert list(side._bot_reactions) == [(CHAT_ID, 2), (CHAT_ID, 3), (CHAT_ID, 4)]


async def test_health(side, api):
    status = await side.health()
    assert status.ok and status.detail == "@bridge_bot"
    api.fail("getMe", 502, "Bad Gateway")
    status = await side.health()
    assert not status.ok


### CLI helpers (side not running)


@pytest.fixture
def idle_side(api, tmp_path) -> TelegramSide:
    """A Telegram side which is not polling."""
    return TelegramSide(
        "", TelegramSettings(), tmp_path, max_download_size=100, bot=api.make_bot()
    )


async def test_check_bot(idle_side):
    info = await idle_side.check_bot()
    assert info["username"] == "bridge_bot"
    assert info["can_read_all_group_messages"] is True


async def test_check_chat(idle_side, api):
    api.handlers["getChat"] = lambda params: CHAT_FULL_INFO
    api.handlers["getChatMember"] = lambda params: {
        "status": "administrator",
        "user": BOT_USER,
        "can_be_edited": False,
        "is_anonymous": False,
        "can_manage_chat": True,
        "can_delete_messages": True,
        "can_manage_video_chats": False,
        "can_restrict_members": False,
        "can_promote_members": False,
        "can_change_info": False,
        "can_invite_users": True,
        "can_post_stories": False,
        "can_edit_stories": False,
        "can_delete_stories": False,
    }
    info = await idle_side.check_chat(CHAT_ID)
    assert info["title"] == "Family"
    assert info["is_admin"] is True
    assert info["can_delete_messages"] is True
    assert api.calls_to("getChatMember")[0].params["user_id"] == BOT_ID


async def test_check_chat_errors(idle_side, api):
    api.fail("getChat", 400, "Bad Request: chat not found")
    with pytest.raises(PermanentError):
        await idle_side.check_chat(CHAT_ID)


async def test_recent_chats_does_not_confirm_updates(idle_side, api):
    other = {"id": -100555, "type": "group", "title": "Other"}
    api.updates = [
        {"update_id": 1, "message": message(1, text="a")},
        {"update_id": 2, "message": message(2, text="b")},
        {"update_id": 3, "message": {**message(3, text="c"), "chat": other}},
    ]
    chats = await idle_side.recent_chats()
    assert [c["id"] for c in chats] == [CHAT_ID, -100555]
    assert chats[0]["title"] == "Family"
    for call in api.calls_to("getUpdates"):
        assert "offset" not in call.params


async def test_recent_chats_conflict(idle_side, api):
    api.fail("getUpdates", 409, "Conflict: terminated by other getUpdates request")
    with pytest.raises(PermanentError):
        await idle_side.recent_chats()


async def test_missing_attachment_file_is_permanent(side, tmp_path):
    gone = Attachment(kind=AttachmentKind.PHOTO, path=tmp_path / "gone.jpg")
    with pytest.raises(PermanentError):
        await side.send_message(str(CHAT_ID), OutgoingMessage(attachments=[gone]))


def long_caption_message(tmp_path: Path, key: str | None) -> OutgoingMessage:
    """Return a message sent as two parts: document, then text."""
    doc = attachment(tmp_path, AttachmentKind.DOCUMENT, "d.pdf")
    return OutgoingMessage(text="x" * 1100, attachments=[doc], idempotency_key=key)


async def test_transient_failure_resumes_with_key(side, api, tmp_path):
    api.fail("sendMessage", 502, "Bad Gateway")
    with pytest.raises(TransientError):
        await side.send_message(str(CHAT_ID), long_caption_message(tmp_path, "ev1"))
    assert len(api.calls_to("sendDocument")) == 1
    refs = await side.send_message(str(CHAT_ID), long_caption_message(tmp_path, "ev1"))
    # Only the text was sent again; text ref first, then the document
    assert len(api.calls_to("sendDocument")) == 1
    assert len(api.calls_to("sendMessage")) == 2
    assert refs == [tg_ref(1002), tg_ref(1001)]
    assert api.calls_to("deleteMessage") == []

    # The key reused after success sends everything again
    refs = await side.send_message(str(CHAT_ID), long_caption_message(tmp_path, "ev1"))
    assert len(api.calls_to("sendDocument")) == 2
    assert refs == [tg_ref(1004), tg_ref(1003)]


async def test_transient_failure_without_key_resends_all(side, api, tmp_path):
    api.fail("sendMessage", 502, "Bad Gateway")
    with pytest.raises(TransientError):
        await side.send_message(str(CHAT_ID), long_caption_message(tmp_path, None))
    await side.send_message(str(CHAT_ID), long_caption_message(tmp_path, None))
    assert len(api.calls_to("sendDocument")) == 2
    assert api.calls_to("deleteMessage") == []


async def test_permanent_failure_after_resume_drops_progress(side, api, tmp_path):
    api.fail("sendMessage", 502, "Bad Gateway")
    with pytest.raises(TransientError):
        await side.send_message(str(CHAT_ID), long_caption_message(tmp_path, "ev2"))
    api.fail("sendMessage", 400, "Bad Request: message text is empty")
    with pytest.raises(PermanentError):
        await side.send_message(str(CHAT_ID), long_caption_message(tmp_path, "ev2"))
    await side.send_message(str(CHAT_ID), long_caption_message(tmp_path, "ev2"))
    assert len(api.calls_to("sendDocument")) == 2


async def test_send_progress_is_bounded(side, api, tmp_path, monkeypatch):
    monkeypatch.setattr(telegram_side, "_SEND_PROGRESS_MEMORY", 2)
    for key in ("a", "b", "c"):
        api.fail("sendMessage", 502, "Bad Gateway")
        with pytest.raises(TransientError):
            await side.send_message(str(CHAT_ID), long_caption_message(tmp_path, key))
    assert list(side._send_progress) == ["b", "c"]


async def test_permanent_failure_keeps_partial_send(side, api, tmp_path, caplog):
    api.fail("sendMessage", 400, "Bad Request: message text is empty")
    with pytest.raises(PermanentError):
        await side.send_message(str(CHAT_ID), long_caption_message(tmp_path, "k"))
    assert api.calls_to("deleteMessage") == []
    assert any(
        r.levelname == "ERROR" and "1001" in r.getMessage() for r in caplog.records
    )


async def test_transient_failure_on_first_part_deletes_nothing(side, api):
    api.fail("sendMessage", 502, "Bad Gateway")
    with pytest.raises(TransientError):
        await side.send_message(str(CHAT_ID), OutgoingMessage(text="x"))
    assert api.calls_to("deleteMessage") == []


def chat_member(status: str, **rights: Any) -> dict:
    """Return the JSON of the bot's chat membership."""
    data = {"status": status, "user": BOT_USER}
    if status == "restricted":
        data |= {
            "is_member": True,
            "can_send_messages": True,
            "can_send_audios": True,
            "can_send_documents": True,
            "can_send_photos": True,
            "can_send_videos": True,
            "can_send_video_notes": True,
            "can_send_voice_notes": True,
            "can_send_polls": True,
            "can_send_other_messages": True,
            "can_add_web_page_previews": True,
            "can_change_info": False,
            "can_invite_users": False,
            "can_pin_messages": False,
            "can_manage_topics": False,
            "can_edit_tag": False,
            "can_react_to_messages": True,
            "until_date": 0,
        }
    if status == "kicked":
        data["until_date"] = 0
    return data | rights


@pytest.mark.parametrize(
    "member, expected",
    [
        (chat_member("member"), True),
        (chat_member("left"), False),
        (chat_member("kicked"), False),
        (chat_member("restricted"), True),
        (chat_member("restricted", can_send_messages=False), False),
    ],
)
async def test_chat_available(idle_side, api, member, expected):
    api.handlers["getChat"] = lambda params: CHAT_FULL_INFO
    api.handlers["getChatMember"] = lambda params: member
    assert await idle_side.chat_available(str(CHAT_ID)) is expected


@pytest.mark.parametrize(
    "code, description, outcome",
    [
        (400, "Bad Request: chat not found", False),
        (403, "Forbidden: bot was kicked from the supergroup chat", False),
        (502, "Bad Gateway", TransientError),
        (400, "Bad Request: something else", PermanentError),
    ],
)
async def test_chat_available_errors(idle_side, api, code, description, outcome):
    api.fail("getChat", code, description)
    if outcome is False:
        assert await idle_side.chat_available(str(CHAT_ID)) is False
    else:
        with pytest.raises(outcome):
            await idle_side.chat_available(str(CHAT_ID))


async def test_unknown_and_repeated_acks_are_ignored(api, events, make_side):
    api.updates = [{"update_id": 10, "message": message(1, text="first")}]
    tg = await make_side()
    try:
        tg.acknowledge("telegram:update:999")
        await wait_until(lambda: len(events) == 1)
        tg.acknowledge("telegram:update:10")
        tg.acknowledge("telegram:update:10")
        await wait_until(lambda: 11 in offsets(api))
    finally:
        await tg.stop()


async def test_stop_does_not_wait_for_unacked_events(api, events, make_side):
    api.updates = [{"update_id": 10, "message": message(1, text="first")}]
    tg = await make_side()
    await wait_until(lambda: len(events) == 1)
    await asyncio.wait_for(tg.stop(), timeout=1)
    assert all(offset is None for offset in offsets(api))


async def test_sink_failure_redelivers_batch(api, tmp_path, monkeypatch, caplog):
    monkeypatch.setattr(telegram_side, "POLL_BACKOFF_MIN", 0.01)
    api.files["a"] = b"AAA"
    api.updates = [
        {"update_id": 10, "message": message(1, text="first")},
        {"update_id": 11, "message": message(2, text="second")},
    ]
    received = []
    failures = ["telegram:update:11"]

    async def sink(event):
        if event.event_id in failures:
            failures.remove(event.event_id)
            raise RuntimeError("queue broken")
        received.append(event.event_id)

    tg = TelegramSide(
        "",
        TelegramSettings(album_delay=0.02),
        tmp_path,
        max_download_size=100,
        bot=api.make_bot(),
    )
    await tg.start(sink)
    try:
        # Update 10 is delivered twice (the core dedupes), 11 after the retry
        await wait_until(lambda: len(received) == 3)
        assert received == [
            "telegram:update:10",
            "telegram:update:10",
            "telegram:update:11",
        ]
        assert all(offset is None for offset in offsets(api))
        for event_id in set(received):
            tg.acknowledge(event_id)
        await wait_until(lambda: 12 in offsets(api))

        # Normal operation afterwards, also for a failing album flush
        failures.append("telegram:update:12")
        api.updates.append({"update_id": 12, "message": album_part(3, "a")})
        await wait_until(lambda: "telegram:update:12" in received)
        tg.acknowledge("telegram:update:12")
        await wait_until(lambda: 13 in offsets(api))
        assert (await tg.health()).ok
    finally:
        await tg.stop()
    errors = [r for r in caplog.records if r.levelname == "ERROR"]
    assert len(errors) == 2
    assert all(r.exc_info for r in errors)


async def test_chat_filter_prevents_downloads(side, events, api):
    api.files.update({"p1": b"jpeg", "a": b"AAA"})
    side.chat_filter = lambda chat_id: chat_id != str(CHAT_ID)
    photo = [
        {
            "file_id": "p1",
            "file_unique_id": "u",
            "width": 1,
            "height": 1,
            "file_size": 4,
        }
    ]
    await feed(side, 1, message=message(1, caption="pic", photo=photo))
    await feed(side, 2, message=album_part(2, "a"))
    await asyncio.sleep(0.15)
    # Both events are delivered (for logging), without attachments
    assert [e.text for e in events] == ["pic", ""]
    assert events[1].extra_sources == []
    assert all(e.attachments == [] for e in events)
    assert api.calls_to("getFile") == []
    assert list(side.media_dir.iterdir()) == []

    # Accepted chats are downloaded as usual
    side.chat_filter = lambda chat_id: True
    await feed(side, 3, message=message(3, photo=photo))
    assert events[-1].attachments[0].path is not None


async def test_original_filename_is_capped(side, events):
    name = "ä" * 200 + ".pdf"  # 404 bytes in UTF-8
    data = message(
        1,
        document={
            "file_id": "d",
            "file_unique_id": "du",
            "file_name": name,
            "file_size": 10**6,
        },
    )
    await feed(side, 1, message=data)
    filename = events[0].attachments[0].filename
    assert len(filename.encode("utf-8")) <= 255
    assert name.startswith(filename)


def test_split_text_avoids_tiny_and_blank_chunks():
    # No cut at the early space: chunks are filled up to the limit
    chunks = split_text("a b" + "c" * 20, [], 10)
    assert [utf16_len(c) for c, _ in chunks] == [10, 10, 3]
    blank = split_text("x" * 9 + " " * 9 + "y", [], 9)
    assert [chunk for chunk, _ in blank] == ["x" * 9, "y"]


async def test_media_not_allowed_keeps_idempotency_key(side, api, tmp_path):
    photo = attachment(tmp_path, AttachmentKind.PHOTO, "p.jpg")
    api.fail("sendPhoto", 400, "Bad Request: not enough rights to send photos")
    sent = []

    def send_message(params):
        sent.append(params["text"])
        if len(sent) == 2:
            raise ApiFailure(502, "Bad Gateway")
        return api._message(params)

    api.handlers["sendMessage"] = send_message
    out = OutgoingMessage(text="word " * 1000, attachments=[photo], idempotency_key="k")
    with pytest.raises(TransientError):
        await side.send_message(str(CHAT_ID), out)
    # The text fallback keeps its progress under a derived key
    assert list(side._send_progress) == ["k:text"]


async def test_chat_available_on_migrated_chat(idle_side, api):
    api.fail(
        "getChat",
        400,
        "Bad Request: group chat was upgraded to a supergroup chat",
        {"migrate_to_chat_id": -1009},
    )
    assert await idle_side.chat_available(str(CHAT_ID)) is False


async def test_user_cache_respects_chat_filter_and_is_bounded(
    side, events, monkeypatch
):
    other = {"id": -100555, "type": "supergroup", "title": "Other"}
    side.chat_filter = lambda chat_id: chat_id == str(CHAT_ID)
    await feed(side, 1, message={**message(1, text="hi"), "chat": other})
    assert side._users == {}
    monkeypatch.setattr(telegram_side, "_USER_MEMORY", 2)
    for index in range(3):
        user = {
            "id": 500 + index,
            "is_bot": False,
            "first_name": "U",
            "username": f"user{index}",
        }
        await feed(side, 2 + index, message=message(2 + index, sender=user, text="x"))
    assert list(side._users) == ["user1", "user2"]


async def test_edit_flushes_buffered_album_first(side, events, api):
    api.files["a"] = b"AAA"
    await feed(side, 1, message=album_part(1, "a"))
    edited = message(9, text="fixed", edit_date=1_700_000_100)
    await feed(side, 2, edited_message=edited)
    assert [type(e).__name__ for e in events] == ["NewMessage", "EditMessage"]


async def test_migrate_from_notice_is_ignored(side, events, caplog):
    caplog.set_level("DEBUG")
    await feed(side, 1, message=message(1, migrate_from_chat_id=-100))
    assert events == []
    assert any("migration notice" in r.getMessage() for r in caplog.records)


async def test_warnings_do_not_log_attachment_reprs(side, caplog):
    att = Attachment(kind=AttachmentKind.PHOTO, path=None, filename="secret.jpg")
    with pytest.raises(PermanentError):
        await side.send_message(str(CHAT_ID), OutgoingMessage(attachments=[att]))
    assert "secret.jpg" not in caplog.text


async def test_non_json_reply_on_send_is_transient(side, api):
    api.fail_raw("sendMessage", 200, b"<html>gateway</html>")
    with pytest.raises(TransientError):
        await side.send_message(str(CHAT_ID), OutgoingMessage(text="x"))


async def test_non_json_get_file_in_album_flush_is_retried(
    api, events, make_side, monkeypatch
):
    monkeypatch.setattr(telegram_side, "POLL_BACKOFF_MIN", 0.01)
    api.files.update({"a": b"AAA", "b": b"BBB"})
    api.fail_raw("getFile", 200, b"not json")
    api.updates = [
        {"update_id": 1, "message": album_part(1, "a")},
        {"update_id": 2, "message": album_part(2, "b")},
    ]
    tg = await make_side()
    try:
        await wait_until(lambda: len(events) == 1)
        assert [a.path.read_bytes() for a in events[0].attachments] == [b"AAA", b"BBB"]
        tg.acknowledge(events[0].event_id)
        await wait_until(lambda: 3 in offsets(api))
    finally:
        await tg.stop()


async def test_album_timer_crash_is_retried_and_skipped(
    api, events, make_side, monkeypatch, caplog
):
    monkeypatch.setattr(telegram_side, "POLL_BACKOFF_MIN", 0.001)
    api.files["a"] = b"AAA"
    api.updates = [
        {"update_id": 1, "message": album_part(1, "a")},
        {"update_id": 2, "message": message(2, text="after")},
    ]
    tg = await make_side()
    original = tg._build_new_message
    attempts = []

    async def build(update_id, messages):
        if messages[0].media_group_id is not None:
            attempts.append(update_id)
            raise RuntimeError("bug in album handling")
        return await original(update_id, messages)

    monkeypatch.setattr(tg, "_build_new_message", build)
    problems = []

    async def watch():
        while True:
            status = await tg.health()
            if not status.ok:
                problems.append(status.detail)
            await asyncio.sleep(0.005)

    watcher = asyncio.create_task(watch())
    try:
        await wait_until(lambda: len(events) == 1)
        assert events[0].text == "after"
        assert len(attempts) == telegram_side.MAX_SINK_FAILURES
        tg.acknowledge(events[0].event_id)
        await wait_until(lambda: 3 in offsets(api))
        assert (await tg.health()).ok
    finally:
        watcher.cancel()
        await tg.stop()
    assert any("failing" in detail for detail in problems)
    assert any("Skipping update 1" in r.getMessage() for r in caplog.records)
    assert any(r.exc_info for r in caplog.records if r.levelname == "ERROR")


async def test_handler_crash_is_counted_and_skipped(
    api, events, make_side, monkeypatch, caplog
):
    monkeypatch.setattr(telegram_side, "POLL_BACKOFF_MIN", 0.001)
    api.updates = [
        {"update_id": 10, "message": message(1, text="bad")},
        {"update_id": 11, "message": message(2, text="fine")},
    ]
    tg = await make_side()
    original = tg.handle_update
    attempts = []

    async def handle_update(update):
        if update.update_id == 10:
            attempts.append(1)
            raise KeyError("malformed")
        await original(update)

    monkeypatch.setattr(tg, "handle_update", handle_update)
    try:
        await wait_until(lambda: len(events) == 1)
        assert len(attempts) == telegram_side.MAX_SINK_FAILURES
        tg.acknowledge(events[0].event_id)
        await wait_until(lambda: 12 in offsets(api))
        assert not tg._poll_task.done()
    finally:
        await tg.stop()
    assert any(
        r.levelname == "ERROR" and "Skipping update 10" in r.getMessage()
        for r in caplog.records
    )


async def test_reaction_flushes_buffered_album_first(side, events, api):
    api.files["a"] = b"AAA"
    await feed(side, 1, message=album_part(1, "a"))
    await feed(
        side,
        2,
        message_reaction={
            "chat": GROUP,
            "message_id": 1,
            "user": BOB,
            "date": 1_700_000_000,
            "old_reaction": [],
            "new_reaction": [{"type": "emoji", "emoji": "👍"}],
        },
    )
    assert [type(e).__name__ for e in events] == ["NewMessage", "Reaction"]


async def test_persistent_download_failures_give_placeholder(
    api, events, make_side, monkeypatch, caplog
):
    monkeypatch.setattr(telegram_side, "POLL_BACKOFF_MIN", 0.001)
    attempts = []

    def get_file(params):
        attempts.append(1)
        raise ApiFailure(502, "Bad Gateway")

    api.handlers["getFile"] = get_file
    photo = [{"file_id": "p1", "file_unique_id": "u", "width": 1, "height": 1}]
    api.updates = [{"update_id": 1, "message": message(1, caption="c", photo=photo)}]
    tg = await make_side()
    try:
        await wait_until(lambda: len(attempts) >= 2)
        status = await tg.health()
        assert not status.ok and status.detail == "media downloads failing"
        await wait_until(lambda: len(events) == 1)
        assert len(attempts) == telegram_side.MAX_DOWNLOAD_FAILURES
        assert events[0].attachments[0].path is None
        tg.acknowledge(events[0].event_id)
        await wait_until(lambda: 2 in offsets(api))
        assert (await tg.health()).ok
    finally:
        await tg.stop()
    assert any("Giving up" in r.getMessage() for r in caplog.records)


async def test_whitespace_only_text(side, api, caplog):
    caplog.set_level("DEBUG")
    with pytest.raises(PermanentError, match="empty message"):
        await side.send_message(str(CHAT_ID), OutgoingMessage(text="   \n "))
    await side.edit_message(tg_ref(5), OutgoingMessage(text="  "))
    assert api.calls_to("sendMessage") == []
    assert api.calls_to("editMessageText") == []


async def test_permanent_poll_error_shows_in_health(api, make_side, monkeypatch):
    monkeypatch.setattr(telegram_side, "POLL_BACKOFF_MAX", 0.05)
    api.fail("getUpdates", 401, "Unauthorized")
    tg = await make_side()
    try:
        await wait_until(lambda: tg._poll_problem is not None)
        status = await tg.health()
        assert not status.ok and "bot token" in status.detail
        await wait_until(lambda: tg._poll_problem is None)
    finally:
        await tg.stop()
