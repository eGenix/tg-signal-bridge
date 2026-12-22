"""Tests for the Signal side, run against the fake signal-cli daemon."""

import asyncio
import base64
import hashlib
import logging
import os
from pathlib import Path

import pytest
from fakes.fake_signal_cli import (
    ACCOUNT,
    ACCOUNT_UUID,
    ALICE_NUMBER,
    ALICE_UUID,
    BOB_NUMBER,
    BOB_UUID,
    GROUP_ID,
    RATELIMIT_ERROR,
    USER_ERROR,
    FakeSignalCli,
    data_message,
    envelope,
)

from tg_signal_bridge.config import SignalSettings
from tg_signal_bridge.model import (
    Attachment,
    AttachmentKind,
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
    Side,
    StyleKind,
    TextStyle,
    TransientError,
)
from tg_signal_bridge.signal_rpc import SignalRpcClient
from tg_signal_bridge.signal_side import SignalSide

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64
WEBP = b"RIFF\x24\x00\x00\x00WEBPVP8 " + b"\x00" * 32
MB = 1024 * 1024


def neutral(user_id: str) -> str:
    """Return the neutral display name used instead of phone numbers."""
    return "Signal user " + hashlib.sha256(user_id.encode()).hexdigest()[:4]


@pytest.fixture
async def server():
    """Run a fake signal-cli daemon."""
    fake = FakeSignalCli(
        groups=[
            {
                "id": GROUP_ID,
                "name": "Test group",
                "isMember": True,
                "members": [
                    {"number": ACCOUNT, "uuid": ACCOUNT_UUID, "isAdmin": True},
                    {"number": ALICE_NUMBER, "uuid": ALICE_UUID, "isAdmin": False},
                ],
            }
        ]
    )
    await fake.start()
    yield fake
    await fake.stop()


class Collector:
    """Event sink collecting events."""

    def __init__(self) -> None:
        """Create an empty collector."""
        self.queue: asyncio.Queue = asyncio.Queue()

    async def __call__(self, event) -> None:
        """Store an event."""
        await self.queue.put(event)

    async def get(self):
        """Return the next event (2 s timeout)."""
        return await asyncio.wait_for(self.queue.get(), 2)

    def assert_empty(self) -> None:
        """Check that no events were delivered."""
        assert self.queue.empty(), self.queue.get_nowait()


@pytest.fixture
async def side(server, tmp_path):
    """A started Signal side connected to the fake daemon."""
    settings = SignalSettings(
        account=ACCOUNT, rpc_host=server.host, rpc_port=server.port
    )
    client = SignalRpcClient(
        server.host,
        server.port,
        account=ACCOUNT,
        timeout=2.0,
        reconnect_delay=0.05,
        max_reconnect_delay=0.2,
    )
    signal = SignalSide(
        settings,
        tmp_path / "media",
        client,
        max_download_size=1000,
        send_interval=0,
    )
    sink = Collector()
    await signal.start(sink)
    await asyncio.wait_for(server.subscribed.wait(), 2)
    signal.sink_for_tests = sink
    yield signal
    await signal.stop()


async def push_and_get(server, side, env, **extra):
    """Push an envelope and return the resulting event."""
    await server.push_envelope(env, **extra)
    return await side.sink_for_tests.get()


async def push_ignored(server, side, env, **extra):
    """Push an envelope which must not produce an event."""
    await server.push_envelope(env, **extra)
    # a marker message afterwards proves the first one was skipped
    marker = envelope(timestamp=999, dataMessage=data_message("marker", timestamp=999))
    await server.push_envelope(marker)
    event = await side.sink_for_tests.get()
    assert event.text == "marker"


def test_protocol():
    """SignalSide implements the Side protocol."""
    settings = SignalSettings(account=ACCOUNT)
    assert isinstance(SignalSide(settings, Path("media")), Side)


### Incoming


async def test_text_message(server, side):
    """A group text message becomes a NewMessage."""
    event = await push_and_get(server, side, envelope(dataMessage=data_message("Hi")))
    assert isinstance(event, NewMessage)
    assert event.text == "Hi"
    assert event.chat_id == GROUP_ID
    # phone numbers are never exposed: no username
    assert event.sender == Sender(Platform.SIGNAL, ALICE_UUID, "Alice", None)
    assert event.source == MessageRef(
        Platform.SIGNAL, GROUP_ID, "1700000100000", ALICE_UUID
    )
    assert event.event_id == f"signal:{ALICE_UUID}:1700000100000:message"
    assert event.timestamp.year == 2023


async def test_sender_without_uuid_or_name(server, side):
    """Sender ID falls back to the number, the name to a neutral form."""
    env = envelope(source_uuid=None, source_name=None, dataMessage=data_message("x"))
    event = await push_and_get(server, side, env)
    assert event.sender.user_id == ALICE_NUMBER
    assert event.sender.display_name == neutral(ALICE_NUMBER)
    assert "+49" not in event.sender.display_name


async def test_own_messages_ignored(server, side):
    """Envelopes from the bridge account are ignored (echo prevention)."""
    env = envelope(
        source_number=ACCOUNT, source_uuid=ACCOUNT_UUID, dataMessage=data_message("x")
    )
    await push_ignored(server, side, env)
    env = envelope(
        source_number=None, source_uuid=ACCOUNT_UUID, dataMessage=data_message("x")
    )
    await push_ignored(server, side, env)


async def test_sync_messages_ignored(server, side):
    """Sync messages are ignored."""
    env = envelope(syncMessage={"sentMessage": {"message": "x"}})
    await push_ignored(server, side, env)


async def test_other_account_ignored(server, side):
    """Notifications for other accounts of the daemon are ignored."""
    await push_ignored(
        server, side, envelope(dataMessage=data_message("x")), account="+491"
    )


async def test_direct_messages_ignored(server, side):
    """Messages outside groups are ignored."""
    await push_ignored(
        server, side, envelope(dataMessage=data_message("x", group_id=None))
    )


async def test_receipts_and_typing_ignored(server, side):
    """Receipts, typing notices and empty messages are ignored."""
    await push_ignored(server, side, envelope(receiptMessage={"isDelivery": True}))
    await push_ignored(server, side, envelope(typingMessage={"action": "STARTED"}))
    await push_ignored(server, side, envelope(dataMessage=data_message(None)))


async def test_invalid_payloads_ignored(server, side):
    """Malformed payloads are logged and skipped."""
    bad_ts = envelope(dataMessage=data_message("x"))
    bad_ts["timestamp"] = "soon"
    await push_ignored(server, side, bad_ts)
    await push_ignored(server, side, envelope(dataMessage=data_message(42)))
    bad_group = data_message("x")
    bad_group["groupInfo"]["groupId"] = 12
    await push_ignored(server, side, envelope(dataMessage=bad_group))
    await push_ignored(
        server, side, envelope(dataMessage=data_message("x", mentions="x"))
    )
    await push_ignored(server, side, {"no": "source"})


async def test_exception_notification(server, side):
    """Receive errors without envelope are logged and skipped."""
    await push_ignored(
        server, side, None, exception={"message": "decrypt failed", "type": "X"}
    )


async def test_styles_and_mentions(server, side):
    """Text styles are mapped and mention placeholders replaced."""
    # learn Bob's name from an earlier message
    await push_and_get(
        server,
        side,
        envelope(
            source_number=BOB_NUMBER,
            source_uuid=BOB_UUID,
            source_name="Bob",
            dataMessage=data_message("hello"),
        ),
    )
    dm = data_message(
        "Hi ￼, look \U0001f600 here",
        mentions=[{"start": 3, "length": 1, "uuid": BOB_UUID, "number": BOB_NUMBER}],
        textStyles=[
            {"start": 0, "length": 2, "style": "BOLD"},
            {"start": 11, "length": 2, "style": "ITALIC"},
            {"start": 0, "length": 1, "style": "UNKNOWN_STYLE"},
        ],
    )
    event = await push_and_get(server, side, envelope(dataMessage=dm))
    assert event.text == "Hi @Bob, look \U0001f600 here"
    assert event.mentions == [
        Mention(3, 4, Sender(Platform.SIGNAL, BOB_UUID, "Bob", None))
    ]
    assert event.styles == [
        TextStyle(0, 2, StyleKind.BOLD),
        TextStyle(14, 2, StyleKind.ITALIC),
    ]


async def test_mention_unknown_user(server, side):
    """Unknown mentioned users get a neutral name, never the number."""
    dm = data_message(
        "￼!",
        mentions=[{"start": 0, "length": 1, "uuid": "u-1", "number": "+4930"}],
    )
    event = await push_and_get(server, side, envelope(dataMessage=dm))
    assert event.text == f"@{neutral('u-1')}!"
    assert event.mentions[0].user.user_id == "u-1"


async def test_quote(server, side):
    """Quotes become reply_to refs with a preview."""
    dm = data_message(
        "answer",
        quote={
            "id": 1_700_000_000_123,
            "author": BOB_NUMBER,
            "authorNumber": BOB_NUMBER,
            "authorUuid": BOB_UUID,
            "text": "question",
            "attachments": [],
        },
    )
    event = await push_and_get(server, side, envelope(dataMessage=dm))
    assert event.reply_to == MessageRef(
        Platform.SIGNAL, GROUP_ID, "1700000000123", BOB_UUID
    )
    assert event.reply_preview == "question"


async def test_quote_of_bridge_message(server, side):
    """Quotes of bridge messages use the account number as author."""
    dm = data_message(
        "answer",
        quote={
            "id": 5,
            "authorNumber": ACCOUNT,
            "authorUuid": ACCOUNT_UUID,
            "text": None,
            "attachments": [],
        },
    )
    event = await push_and_get(server, side, envelope(dataMessage=dm))
    assert event.reply_to == MessageRef(Platform.SIGNAL, GROUP_ID, "5", ACCOUNT)
    assert event.reply_preview is None


async def test_reaction(server, side):
    """Reactions are mapped, including removals."""
    reaction = {
        "emoji": "\U0001f984",
        "targetAuthor": ACCOUNT,
        "targetAuthorNumber": ACCOUNT,
        "targetAuthorUuid": ACCOUNT_UUID,
        "targetSentTimestamp": 1_700_000_000_001,
        "isRemove": False,
    }
    event = await push_and_get(
        server, side, envelope(dataMessage=data_message(None, reaction=reaction))
    )
    assert isinstance(event, Reaction)
    assert event.emoji == "\U0001f984"
    assert not event.remove
    assert event.target == MessageRef(
        Platform.SIGNAL, GROUP_ID, "1700000000001", ACCOUNT
    )
    assert event.event_id == f"signal:{ALICE_UUID}:1700000100000:reaction"
    reaction["isRemove"] = True
    event = await push_and_get(
        server,
        side,
        envelope(timestamp=2, dataMessage=data_message(None, reaction=reaction)),
    )
    assert event.remove


async def test_invalid_reaction_ignored(server, side):
    """Reactions with bogus emoji are ignored."""
    reaction = {
        "emoji": "x" * 100,
        "targetAuthorNumber": ACCOUNT,
        "targetSentTimestamp": 1,
        "isRemove": False,
    }
    await push_ignored(
        server, side, envelope(dataMessage=data_message(None, reaction=reaction))
    )


async def test_remote_delete(server, side):
    """Remote deletes become DeleteMessage events."""
    dm = data_message(None, remoteDelete={"targetTimestamp": 77, "timestamp": 77})
    event = await push_and_get(server, side, envelope(dataMessage=dm))
    assert isinstance(event, DeleteMessage)
    assert event.target == MessageRef(Platform.SIGNAL, GROUP_ID, "77", ALICE_UUID)
    assert event.event_id.endswith(":delete")


async def test_edit(server, side):
    """Edits become EditMessage events targeting the original timestamp."""
    env = envelope(
        timestamp=1_700_000_200_000,
        editMessage={
            "targetSentTimestamp": 1_700_000_100_000,
            "dataMessage": data_message(
                "fixed",
                timestamp=1_700_000_200_000,
                textStyles=[{"start": 0, "length": 5, "style": "STRIKETHROUGH"}],
            ),
        },
    )
    event = await push_and_get(server, side, env)
    assert isinstance(event, EditMessage)
    assert event.text == "fixed"
    assert event.styles == [TextStyle(0, 5, StyleKind.STRIKETHROUGH)]
    assert event.target == MessageRef(
        Platform.SIGNAL, GROUP_ID, "1700000100000", ALICE_UUID
    )
    assert event.event_id == f"signal:{ALICE_UUID}:1700000200000:edit"


async def test_attachments(server, side):
    """Attachments are downloaded into the media dir."""
    server.attachments["att1"] = PNG
    server.attachments["att2"] = b"voice"
    dm = data_message(
        "pics",
        attachments=[
            {
                "contentType": "image/png",
                "filename": "../../etc/passwd",
                "id": "att1",
                "size": len(PNG),
                "width": 10,
                "height": 20,
                "caption": None,
                "uploadTimestamp": 1,
                "isVoiceNote": False,
            },
            {
                "contentType": "audio/aac",
                "filename": None,
                "id": "att2",
                "size": 5,
                "width": None,
                "height": None,
                "isVoiceNote": True,
            },
        ],
    )
    event = await push_and_get(server, side, envelope(dataMessage=dm))
    photo, voice = event.attachments
    assert photo.kind is AttachmentKind.PHOTO
    assert photo.path.read_bytes() == PNG
    assert photo.path.parent == side.media_dir
    assert photo.filename == "passwd"
    assert (photo.width, photo.height, photo.size) == (10, 20, len(PNG))
    assert photo.content_type == "image/png"
    assert voice.kind is AttachmentKind.VOICE
    assert voice.path.read_bytes() == b"voice"
    assert voice.path != photo.path
    assert photo.path.stat().st_mode & 0o077 == 0


async def test_attachment_kinds(server, side):
    """Content types map to attachment kinds."""
    for name, (mime, kind) in {
        "a": ("video/mp4", AttachmentKind.VIDEO),
        "b": ("image/gif", AttachmentKind.ANIMATION),
        "c": ("audio/mpeg", AttachmentKind.AUDIO),
        "d": ("application/pdf", AttachmentKind.DOCUMENT),
        "e": (None, AttachmentKind.DOCUMENT),
    }.items():
        server.attachments[name] = b"x"
        dm = data_message(
            None, attachments=[{"id": name, "contentType": mime, "size": 1}]
        )
        event = await push_and_get(server, side, envelope(dataMessage=dm))
        assert event.attachments[0].kind is kind, mime


async def test_attachment_too_large(server, side):
    """Oversized attachments are not downloaded."""
    server.attachments["big"] = b"x" * 2000
    dm = data_message(
        None,
        attachments=[
            {"id": "big", "contentType": "video/mp4", "filename": "a.mp4", "size": 2000}
        ],
    )
    event = await push_and_get(server, side, envelope(dataMessage=dm))
    assert event.attachments[0].path is None
    assert event.attachments[0].filename == "a.mp4"
    assert server.calls("getAttachment") == []


async def test_attachment_lying_about_size(server, side):
    """Actual data larger than the limit is discarded."""
    server.attachments["big"] = b"x" * 2000
    dm = data_message(
        None, attachments=[{"id": "big", "contentType": "video/mp4", "size": 1}]
    )
    event = await push_and_get(server, side, envelope(dataMessage=dm))
    assert event.attachments[0].path is None
    assert list(side.media_dir.iterdir()) == []


async def test_attachment_download_error(server, side):
    """Failed downloads give a placeholder attachment."""
    dm = data_message(
        "x", attachments=[{"id": "missing", "contentType": "image/png", "size": 1}]
    )
    event = await push_and_get(server, side, envelope(dataMessage=dm))
    assert event.attachments[0].path is None


async def test_sticker(server, side):
    """Stickers are fetched via getSticker."""
    server.stickers[("aabb", 3)] = WEBP
    dm = data_message(None, sticker={"packId": "aabb", "stickerId": 3})
    event = await push_and_get(server, side, envelope(dataMessage=dm))
    (sticker,) = event.attachments
    assert sticker.kind is AttachmentKind.STICKER
    assert sticker.content_type == "image/webp"
    assert sticker.path.read_bytes() == WEBP


async def test_sticker_unsupported(server, side):
    """Stickers in unknown formats have no file."""
    server.stickers[("aabb", 4)] = b'{"lottie": true}'
    dm = data_message(None, sticker={"packId": "aabb", "stickerId": 4})
    event = await push_and_get(server, side, envelope(dataMessage=dm))
    assert event.attachments[0].path is None


async def test_poll_and_contact(server, side):
    """Polls and shared contacts are mapped."""
    dm = data_message(
        None,
        pollCreate={"question": "Lunch?", "allowMultiple": True, "options": ["A", "B"]},
    )
    event = await push_and_get(server, side, envelope(dataMessage=dm))
    assert event.poll.question == "Lunch?"
    assert event.poll.options == ("A", "B")
    assert event.poll.multiple_answers
    dm = data_message(
        None,
        contacts=[
            {
                "name": {"given": "Carol", "family": "Smith", "nickname": None},
                "phone": [{"value": "+4940", "type": "MOBILE", "label": None}],
                "organization": None,
            }
        ],
    )
    event = await push_and_get(server, side, envelope(timestamp=3, dataMessage=dm))
    assert event.contact.name == "Carol Smith"
    assert event.contact.phone_number == "+4940"


async def test_on_start_notification_format(server, side):
    """Notifications without subscription wrapper are understood too."""
    await side._handle_notification(
        "receive",
        {"account": ACCOUNT, "envelope": envelope(dataMessage=data_message("y"))},
    )
    event = await side.sink_for_tests.get()
    assert event.text == "y"


### Outgoing


async def test_send_text_with_styles_and_mentions(server, side):
    """Text, styles, mentions and quotes are mapped to send params."""
    message = OutgoingMessage(
        text="Ann: hi @Alice",
        styles=[
            TextStyle(0, 4, StyleKind.BOLD),
            TextStyle(5, 2, StyleKind.SPOILER),
            TextStyle(5, 2, StyleKind.UNDERLINE),
        ],
        mentions=[
            Mention(8, 6, Sender(Platform.SIGNAL, ALICE_UUID, "Alice", ALICE_NUMBER))
        ],
        reply_to=MessageRef(Platform.SIGNAL, GROUP_ID, "1234", BOB_UUID),
    )
    refs = await side.send_message(GROUP_ID, message)
    params = server.calls("send")[-1]
    assert params["groupId"] == GROUP_ID
    assert params["message"] == "Ann: hi @Alice"
    # UNDERLINE gets downgraded to ITALIC
    assert params["textStyles"] == ["0:4:BOLD", "5:2:SPOILER", "5:2:ITALIC"]
    assert params["mentions"] == [f"8:6:{ALICE_UUID}"]
    assert params["quoteTimestamp"] == 1234
    assert params["quoteAuthor"] == BOB_UUID
    assert "quoteMessage" not in params
    assert params["account"] == ACCOUNT
    assert "attachments" not in params
    assert refs == [
        MessageRef(Platform.SIGNAL, GROUP_ID, str(1_700_000_000_000), ACCOUNT)
    ]


async def test_send_reply_with_quote_text(server, side):
    """The quoted text goes along, so that Signal apps can show it."""
    message = OutgoingMessage(
        text="Ann: yes",
        reply_to=MessageRef(Platform.SIGNAL, GROUP_ID, "1234", BOB_UUID),
        quote_text="Pizza tonight?",
    )
    await side.send_message(GROUP_ID, message)
    params = server.calls("send")[-1]
    assert params["quoteMessage"] == "Pizza tonight?"
    assert params["quoteAuthor"] == BOB_UUID


async def test_send_attachments(server, side, tmp_path):
    """Attachments are sent as data URIs."""
    path = tmp_path / "a b;c.png"
    path.write_bytes(PNG)
    doc = tmp_path / "notes.txt"
    doc.write_bytes(b"hello")
    message = OutgoingMessage(
        text="",
        attachments=[
            Attachment(AttachmentKind.PHOTO, path, "a b;c.png", "image/png"),
            Attachment(AttachmentKind.DOCUMENT, doc, None, None),
            Attachment(AttachmentKind.DOCUMENT, None, "gone.bin"),
        ],
    )
    await side.send_message(GROUP_ID, message)
    params = server.calls("send")[-1]
    png, txt = params["attachments"]
    assert png == (
        "data:image/png;filename=a_b_c.png;base64," + base64.b64encode(PNG).decode()
    )
    assert txt == "data:text/plain;filename=notes.txt;base64,aGVsbG8="


async def test_send_reply_without_author_fails(side):
    """Replies need the target author."""
    message = OutgoingMessage(
        text="x", reply_to=MessageRef(Platform.SIGNAL, GROUP_ID, "1", None)
    )
    with pytest.raises(PermanentError):
        await side.send_message(GROUP_ID, message)


async def test_send_reply_to_telegram_ref_fails(side):
    """Replies to refs of the other platform are a bug."""
    message = OutgoingMessage(
        text="x", reply_to=MessageRef(Platform.TELEGRAM, "-100", "1", None)
    )
    with pytest.raises(PermanentError):
        await side.send_message(GROUP_ID, message)


async def test_send_errors(server, side):
    """RPC errors are mapped to transient and permanent errors."""
    server.fail_next("send", USER_ERROR, "Group not found")
    with pytest.raises(PermanentError):
        await side.send_message(GROUP_ID, OutgoingMessage(text="x"))
    server.fail_next("send", RATELIMIT_ERROR, "slow down")
    with pytest.raises(TransientError):
        await side.send_message(GROUP_ID, OutgoingMessage(text="x"))


async def test_send_group_results_failures(server, side):
    """Group sends failing for all recipients are mapped by failure type."""
    results = {
        "timestamp": 5,
        "results": [
            {"type": "RATE_LIMIT_FAILURE", "retryAfterSeconds": 9, "groupId": GROUP_ID},
            {"type": "NETWORK_FAILURE", "groupId": GROUP_ID},
        ],
    }
    server.set_handler("send", lambda p: results)
    with pytest.raises(TransientError) as info:
        await side.send_message(GROUP_ID, OutgoingMessage(text="x"))
    assert info.value.retry_after == 9
    results["results"] = [{"type": "UNREGISTERED_FAILURE"}]
    with pytest.raises(PermanentError):
        await side.send_message(GROUP_ID, OutgoingMessage(text="x"))
    results["results"] = [{"type": "UNREGISTERED_FAILURE"}, {"type": "SUCCESS"}]
    refs = await side.send_message(GROUP_ID, OutgoingMessage(text="x"))
    assert refs[0].message_id == "5"
    results["results"] = []
    assert await side.send_message(GROUP_ID, OutgoingMessage(text="x"))


async def test_send_invalid_result(server, side):
    """A send result without timestamp is a permanent error."""
    server.set_handler("send", lambda p: {"results": []})
    with pytest.raises(PermanentError):
        await side.send_message(GROUP_ID, OutgoingMessage(text="x"))


async def test_edit_message(server, side):
    """Edits are sends with editTimestamp."""
    target = MessageRef(Platform.SIGNAL, GROUP_ID, "1700000000000", ACCOUNT)
    await side.edit_message(
        target,
        OutgoingMessage(text="Ann: new", styles=[TextStyle(0, 4, StyleKind.BOLD)]),
    )
    params = server.calls("send")[-1]
    assert params["editTimestamp"] == 1_700_000_000_000
    assert params["message"] == "Ann: new"
    assert params["textStyles"] == ["0:4:BOLD"]
    assert params["groupId"] == GROUP_ID


async def test_edit_foreign_message_fails(side):
    """Only messages sent by the bridge can be edited."""
    target = MessageRef(Platform.SIGNAL, GROUP_ID, "1", ALICE_UUID)
    with pytest.raises(PermanentError):
        await side.edit_message(target, OutgoingMessage(text="x"))


async def test_delete_message(server, side):
    """Deletes use remoteDelete."""
    await side.delete_message(MessageRef(Platform.SIGNAL, GROUP_ID, "42", ACCOUNT))
    params = server.calls("remoteDelete")[-1]
    assert params == {"groupId": GROUP_ID, "targetTimestamp": 42, "account": ACCOUNT}


async def test_delete_invalid_ref(side):
    """Non numeric timestamps are rejected."""
    with pytest.raises(PermanentError):
        await side.delete_message(MessageRef(Platform.SIGNAL, GROUP_ID, "abc", ACCOUNT))


async def test_send_reaction(server, side):
    """Any emoji can be sent natively."""
    target = MessageRef(Platform.SIGNAL, GROUP_ID, "42", ALICE_UUID)
    assert await side.send_reaction(target, "\U0001f984") is True
    assert await side.send_reaction(target, "\U0001f984", remove=True) is True
    first, second = server.calls("sendReaction")
    assert first == {
        "groupId": GROUP_ID,
        "emoji": "\U0001f984",
        "targetAuthor": ALICE_UUID,
        "targetTimestamp": 42,
        "remove": False,
        "account": ACCOUNT,
    }
    assert second["remove"] is True


async def test_send_reaction_without_author_fails(side):
    """Reactions need the target author."""
    with pytest.raises(PermanentError):
        await side.send_reaction(MessageRef(Platform.SIGNAL, GROUP_ID, "1"), "x")


### Health and helpers


async def test_health(server, side):
    """Health reports the daemon version and account."""
    status = await side.health()
    assert status.ok
    assert status.platform is Platform.SIGNAL
    assert "0.13.99" in status.detail


async def test_health_unknown_account(server, side):
    """Health fails if the account is not registered in the daemon."""
    server.accounts = {"+49999": "x"}
    status = await side.health()
    assert not status.ok
    assert "not registered" in status.detail


async def test_health_disconnected(server, side):
    """Health fails when the daemon is down."""
    await server.stop()
    await asyncio.sleep(0.05)
    status = await side.health()
    assert not status.ok


async def test_list_groups(server, side):
    """Groups are listed with id, name and members."""
    groups = await side.list_groups()
    assert groups == [
        {"id": GROUP_ID, "name": "Test group", "members": [ACCOUNT, ALICE_NUMBER]}
    ]


async def test_register_and_verify(server, side):
    """Registration helpers pass the right params."""
    await side.register("+4917", captcha="signalcaptcha://abc", voice=True)
    await side.verify("+4917", "123-456", pin="1234")
    assert server.calls("register")[-1] == {
        "account": "+4917",
        "captcha": "signalcaptcha://abc",
        "voice": True,
    }
    assert server.calls("verify")[-1] == {
        "account": "+4917",
        "verificationCode": "123456",
        "pin": "1234",
    }


async def test_own_uuid_learned(server, side):
    """The account UUID is learned from listAccounts at start."""
    assert side.own_uuid == ACCOUNT_UUID


async def test_reconnect_keeps_receiving(server, side):
    """Messages keep flowing after a daemon restart."""
    await server.drop_connections()
    await asyncio.wait_for(server.subscribed.wait(), 2)
    event = await push_and_get(server, side, envelope(dataMessage=data_message("back")))
    assert event.text == "back"


async def test_group_errors_marked_chat_unavailable(server, side):
    """Group level errors are permanent and marked as chat unavailable."""
    server.fail_next("send", USER_ERROR, "User is not a member in group: Test")
    with pytest.raises(PermanentError, match="^chat unavailable:"):
        await side.send_message(GROUP_ID, OutgoingMessage(text="x"))
    server.fail_next("sendReaction", USER_ERROR, "Group not found: abc")
    target = MessageRef(Platform.SIGNAL, GROUP_ID, "1", ALICE_UUID)
    with pytest.raises(PermanentError, match="^chat unavailable:"):
        await side.send_reaction(target, "x")


async def test_display_name_sanitized(server, side):
    """Control characters in display names are removed."""
    env = envelope(source_name="Eve‮\nX", dataMessage=data_message("x"))
    event = await push_and_get(server, side, env)
    assert event.sender.display_name == "Eve X"


def test_acknowledge_is_noop():
    """acknowledge() exists and does nothing for Signal."""
    side = SignalSide(SignalSettings(account=ACCOUNT), Path("media"))
    assert side.acknowledge("signal:x:1:message") is None


async def test_new_message_has_no_extra_sources(server, side):
    """Signal messages never carry extra sources."""
    event = await push_and_get(server, side, envelope(dataMessage=data_message("x")))
    assert event.extra_sources == []


async def test_chat_available(server, side):
    """A group the account is a member of is available."""
    assert await side.chat_available(GROUP_ID) is True
    assert await side.chat_available("unknown=") is False


@pytest.mark.parametrize(
    "changes",
    [
        {"isMember": False},
        {"isBlocked": True},
        {"isTerminated": True},
        {"permissionSendMessage": "ONLY_ADMINS", "members": []},
    ],
)
async def test_chat_unavailable(server, side, changes):
    """Non-members, blocked/terminated groups and admin-only groups fail."""
    server.groups[0].update(changes)
    assert await side.chat_available(GROUP_ID) is False


async def test_chat_available_admin_only_as_admin(server, side):
    """Admin-only groups are available if the account is an admin."""
    server.groups[0]["permissionSendMessage"] = "ONLY_ADMINS"
    assert await side.chat_available(GROUP_ID) is True


async def test_chat_available_unregistered(server, side):
    """An account unknown to signal-cli gives False."""
    server.accounts = {"+49999": "x", "+49998": "y"}
    assert await side.chat_available(GROUP_ID) is False


async def test_chat_available_disconnected(server, side):
    """Connection problems raise TransientError."""
    server.silent.add("listGroups")
    side.client.timeout = 0.2
    with pytest.raises(TransientError):
        await side.chat_available(GROUP_ID)


### Author fields on target refs (strict store lookup)


def _reaction(**authors):
    """Build a reaction payload with the given author fields."""
    return {"emoji": "x", "targetSentTimestamp": 9, "isRemove": False, **authors}


@pytest.mark.parametrize(
    ("authors", "expected"),
    [
        ({"targetAuthorUuid": BOB_UUID, "targetAuthorNumber": BOB_NUMBER}, BOB_UUID),
        ({"targetAuthorNumber": BOB_NUMBER}, BOB_NUMBER),
        ({"targetAuthor": BOB_UUID}, BOB_UUID),
        ({"targetAuthor": BOB_NUMBER}, BOB_NUMBER),
        ({"targetAuthorUuid": ACCOUNT_UUID}, ACCOUNT),
        ({}, None),
    ],
)
async def test_reaction_target_author(server, side, authors, expected):
    """Reaction targets carry the target author, None if unknown."""
    dm = data_message(None, reaction=_reaction(**authors))
    event = await push_and_get(server, side, envelope(dataMessage=dm))
    assert isinstance(event, Reaction)
    assert event.target.author == expected


@pytest.mark.parametrize(
    ("authors", "expected"),
    [
        ({"authorUuid": BOB_UUID, "authorNumber": BOB_NUMBER}, BOB_UUID),
        ({"author": BOB_NUMBER}, BOB_NUMBER),
        ({}, None),
    ],
)
async def test_quote_author(server, side, authors, expected):
    """Reply targets carry the quote author, None if unknown."""
    dm = data_message("re", quote={"id": 5, "text": "q", **authors})
    event = await push_and_get(server, side, envelope(dataMessage=dm))
    assert event.reply_to == MessageRef(Platform.SIGNAL, GROUP_ID, "5", expected)


async def test_edit_and_delete_author_is_sender(server, side):
    """Edit/delete targets carry the sender (UUID, else number) as author."""
    env = envelope(
        source_uuid=None,
        editMessage={"targetSentTimestamp": 7, "dataMessage": data_message("e")},
    )
    event = await push_and_get(server, side, env)
    assert event.target.author == ALICE_NUMBER
    dm = data_message(None, remoteDelete={"targetTimestamp": 7})
    event = await push_and_get(server, side, envelope(timestamp=5, dataMessage=dm))
    assert event.target.author == ALICE_UUID
    assert event.target.author == event.sender.user_id


async def test_phone_numbers_masked_in_logs(server, side, caplog):
    """Phone numbers in log messages are masked."""
    caplog.set_level("DEBUG", logger="tg_signal_bridge.signal_side")
    env = envelope(source_uuid=None, dataMessage=data_message("x", group_id=None))
    await push_ignored(server, side, env)
    assert ALICE_NUMBER not in caplog.text
    assert ALICE_NUMBER[-2:] in caplog.text


async def test_stop_receiving(server, side):
    """stop_receiving() unsubscribes, drops late notifications, keeps sending."""
    # the envelope signal-cli is processing while unsubscribing is delivered
    server.in_flight.append(envelope(dataMessage=data_message("in flight")))
    await side.stop_receiving()
    assert side.sink_for_tests.queue.get_nowait().text == "in flight"
    assert server.subscription_count() == 0
    assert len(server.calls("unsubscribeReceive")) == 1
    # a late notification (as if signal-cli was processing it) is dropped
    await side._handle_notification(
        "receive",
        {"account": ACCOUNT, "envelope": envelope(dataMessage=data_message("y"))},
    )
    side.sink_for_tests.assert_empty()
    refs = await side.send_message(GROUP_ID, OutgoingMessage(text="still works"))
    assert refs
    # idempotent, and stop() does not unsubscribe again
    await side.stop_receiving()
    await side.stop()
    assert len(server.calls("unsubscribeReceive")) == 1


async def test_stop_implies_stop_receiving(server, side):
    """stop() unsubscribes before disconnecting."""
    await side.stop()
    assert len(server.calls("unsubscribeReceive")) == 1


async def test_stop_receiving_unsubscribe_error(server, side, caplog):
    """A failing unsubscribe is logged; receiving still stops."""
    server.fail_next("unsubscribeReceive", -32603, "boom")
    await side.stop_receiving()
    assert "subscription failed" in caplog.text
    await side._handle_notification(
        "receive",
        {"account": ACCOUNT, "envelope": envelope(dataMessage=data_message("y"))},
    )
    side.sink_for_tests.assert_empty()


### Review fixes


def _att(att_id, mime="image/png", size=1, **extra):
    """Build an attachment payload."""
    return {"id": att_id, "contentType": mime, "size": size, **extra}


async def test_chat_filter_skips_downloads(server, side):
    """Chats not passing the filter get no downloads; the event still comes."""
    server.attachments["a"] = PNG
    server.stickers[("aabb", 1)] = WEBP
    side.chat_filter = lambda chat_id: chat_id != GROUP_ID
    dm = data_message(
        "x", attachments=[_att("a")], sticker={"packId": "aabb", "stickerId": 1}
    )
    event = await push_and_get(server, side, envelope(dataMessage=dm))
    assert event.text == "x"
    assert event.attachments == []
    assert server.calls("getAttachment") == []
    assert server.calls("getSticker") == []
    side.chat_filter = lambda chat_id: True
    event = await push_and_get(server, side, envelope(timestamp=2, dataMessage=dm))
    assert len(event.attachments) == 2


async def test_disk_names_generated(server, side):
    """Files get generated names; the original name is capped metadata."""
    server.attachments["a"] = PNG
    long_name = "ä" * 200 + ".png"
    dm = data_message(None, attachments=[_att("a", filename=long_name)])
    event = await push_and_get(server, side, envelope(dataMessage=dm))
    (att,) = event.attachments
    assert "ä" not in att.path.name
    assert att.path.name.startswith("signal-")
    assert att.path.suffix == ".png"
    assert len(att.filename.encode()) <= 255
    assert att.filename.endswith(".png")
    assert att.filename.startswith("ää")


async def test_lone_surrogates_replaced(server, side):
    """Lone surrogates in texts are replaced, ranges stay valid."""
    dm = data_message(
        "\ud800 hi", textStyles=[{"start": 2, "length": 2, "style": "BOLD"}]
    )
    event = await push_and_get(server, side, envelope(dataMessage=dm))
    assert event.text == "� hi"
    assert event.styles == [TextStyle(2, 2, StyleKind.BOLD)]


def test_default_limits_from_settings():
    """Download and line limits derive from the settings (25 MB default)."""
    side = SignalSide(SignalSettings(account=ACCOUNT), Path("media"))
    assert side.max_download_size == 25 * MB
    assert side.client.max_line_size == int(25 * MB * 1.4) + MB


async def test_handler_failures_reported_by_health(server, side):
    """Five failed notifications in a row make the side unhealthy."""
    side.client.handler_failures = 5
    status = await side.health()
    assert not status.ok
    assert "failed" in status.detail
    side.client.handler_failures = 0
    assert (await side.health()).ok


async def test_health_not_subscribed(server, side):
    """health() reports a missing subscription."""
    for _ in range(1000):
        server.fail_next("subscribeReceive", -1, "busy")
    await server.drop_connections()
    async with asyncio.timeout(2):
        while len(server.calls("subscribeReceive")) < 3:
            await asyncio.sleep(0.01)
    status = await side.health()
    assert not status.ok
    assert "not subscribed" in status.detail
    server._failures.clear()
    await asyncio.wait_for(server.subscribed.wait(), 3)
    async with asyncio.timeout(2):
        while not (await side.health()).ok:
            await asyncio.sleep(0.02)


async def test_transient_download_error(server, side):
    """A transient getAttachment failure gives path=None, message delivered."""
    server.attachments["a"] = PNG
    server.fail_next("getAttachment", -3, "network")
    dm = data_message("x", attachments=[_att("a")])
    event = await push_and_get(server, side, envelope(dataMessage=dm))
    assert event.text == "x"
    assert event.attachments[0].path is None


async def test_files_removed_on_parse_failure(server, side):
    """Files written for a message are deleted if parsing fails later."""
    server.attachments["a"] = PNG
    dm = data_message(
        "x", attachments=[_att("a")], sticker={"packId": "aabb", "stickerId": "bad"}
    )
    await push_ignored(server, side, envelope(dataMessage=dm))
    assert list(side.media_dir.iterdir()) == []


async def test_send_timeout_scaled_and_warned(server, side, tmp_path, caplog):
    """Sends time out after a size scaled timeout and warn about duplicates."""
    assert side.send_timeout(0) == 60
    assert side.send_timeout(5 * MB) == 110
    assert side.send_timeout(500 * MB) == 300
    side.send_timeout_base = 0.1
    server.silent.add("send")
    path = tmp_path / "a.png"
    path.write_bytes(PNG)
    message = OutgoingMessage(
        text="x", attachments=[Attachment(AttachmentKind.PHOTO, path, "a.png")]
    )
    with pytest.raises(TransientError):
        await side.send_message(GROUP_ID, message)
    assert "duplicate" in caplog.text


async def test_proof_required(server, side, caplog):
    """Proof required failures are transient with a long retry_after."""
    results = {
        "timestamp": 5,
        "results": [
            {"type": "RATE_LIMIT_FAILURE", "token": "abc", "retryAfterSeconds": 10}
        ],
    }
    server.set_handler("send", lambda p: results)
    with pytest.raises(TransientError) as info:
        await side.send_message(GROUP_ID, OutgoingMessage(text="x"))
    assert info.value.retry_after >= 300
    assert "challenge" in caplog.text


async def test_mixed_failures_transient(server, side):
    """All failed with any network failure is transient; floats accepted."""
    results = {
        "timestamp": 5,
        "results": [
            {"type": "NETWORK_FAILURE"},
            {"type": "UNREGISTERED_FAILURE"},
            {"type": "RATE_LIMIT_FAILURE", "retryAfterSeconds": 2.5},
        ],
    }
    server.set_handler("send", lambda p: results)
    with pytest.raises(TransientError) as info:
        await side.send_message(GROUP_ID, OutgoingMessage(text="x"))
    assert info.value.retry_after == 2.5


async def test_view_once_not_forwarded(server, side):
    """View-once media is replaced by a placeholder line."""
    server.attachments["a"] = PNG
    dm = data_message("look", viewOnce=True, attachments=[_att("a")])
    event = await push_and_get(server, side, envelope(dataMessage=dm))
    assert event.attachments == []
    assert event.text == "look\n[view-once media not forwarded]"
    assert "emulated" not in event.text
    assert server.calls("getAttachment") == []
    dm = data_message(None, viewOnce=True, attachments=[_att("a")])
    event = await push_and_get(server, side, envelope(timestamp=2, dataMessage=dm))
    assert event.text == "[view-once media not forwarded]"


@pytest.mark.parametrize(
    ("value", "expected"),
    [(3600, 3600), (0, None), (None, None), (10**9, 28 * 24 * 3600)],
)
async def test_expires_in(server, side, value, expected):
    """The disappearing message timer is passed on, capped."""
    dm = data_message("x", expiresInSeconds=value)
    event = await push_and_get(server, side, envelope(dataMessage=dm))
    assert event.expires_in == expected


async def test_expires_in_invalid(server, side):
    """Negative or non integer timers are rejected."""
    await push_ignored(
        server, side, envelope(dataMessage=data_message("x", expiresInSeconds=-5))
    )
    await push_ignored(
        server, side, envelope(dataMessage=data_message("x", expiresInSeconds="1"))
    )


@pytest.mark.parametrize("mime", ["image/png\n", "imäge/png", "image/png; x=1"])
async def test_content_type_strict(server, side, mime):
    """Content types must fully match an ASCII MIME pattern."""
    server.attachments["a"] = PNG
    dm = data_message(None, attachments=[_att("a", mime=mime)])
    event = await push_and_get(server, side, envelope(dataMessage=dm))
    assert event.attachments[0].content_type is None


async def test_group_terminated_error(server, side):
    """Terminated groups are reported as chat unavailable."""
    server.fail_next("send", -32603, "Group is terminated")
    with pytest.raises(PermanentError, match="^chat unavailable:"):
        await side.send_message(GROUP_ID, OutgoingMessage(text="x"))


async def test_leftover_placeholders_and_overlapping_mentions(server, side):
    """Overlapping mentions are normalized; leftover U+FFFC become '@?'."""
    dm = data_message(
        "￼ ￼",
        mentions=[
            {"start": 0, "length": 1, "uuid": "u-1"},
            {"start": 0, "length": 1, "uuid": "u-2"},
        ],
    )
    event = await push_and_get(server, side, envelope(dataMessage=dm))
    assert event.text == f"@{neutral('u-1')} @?"
    assert len(event.mentions) == 1


async def test_missing_account_dropped(server, side):
    """Notifications without account are dropped."""
    await side._handle_notification(
        "receive", {"envelope": envelope(dataMessage=data_message("y"))}
    )
    side.sink_for_tests.assert_empty()


async def test_zero_timestamp_rejected(server, side):
    """Zero timestamps are rejected."""
    await push_ignored(
        server, side, envelope(timestamp=0, dataMessage=data_message("x"))
    )


async def test_media_dir_private(server, side):
    """The media dir is made private on start."""
    assert side.media_dir.stat().st_mode & 0o777 == 0o700


async def test_media_dir_permissions_fixed(server, tmp_path):
    """Existing media dirs with loose permissions are tightened."""
    media = tmp_path / "loose"
    media.mkdir(mode=0o755)
    os.chmod(media, 0o755)
    signal = SignalSide(
        SignalSettings(account=ACCOUNT, rpc_host=server.host, rpc_port=server.port),
        media,
    )
    await signal.start(Collector())
    assert media.stat().st_mode & 0o777 == 0o700
    await signal.stop()


async def test_own_uuid_retried(server, tmp_path):
    """The account UUID lookup is retried until it succeeds."""
    server.fail_next("listAccounts", -1, "not ready")
    server.fail_next("listAccounts", -3, "io")
    client = SignalRpcClient(
        server.host, server.port, account=ACCOUNT, reconnect_delay=0.02
    )
    signal = SignalSide(
        SignalSettings(account=ACCOUNT), tmp_path / "m", client, send_interval=0
    )
    await signal.start(Collector())
    async with asyncio.timeout(2):
        while signal.own_uuid is None:
            await asyncio.sleep(0.01)
    assert signal.own_uuid == ACCOUNT_UUID
    await signal.stop()


async def test_exception_payload_not_logged(server, side, caplog):
    """Receive error payloads are not logged with their content."""
    caplog.set_level(logging.DEBUG)
    await push_ignored(
        server, side, None, exception={"message": "secret +4915100000009", "type": "X"}
    )
    assert "secret" not in caplog.text
    assert "+4915100000009" not in caplog.text


### Re-check fixes


async def test_data_message_timestamp_validated(server, side):
    """Invalid dataMessage timestamps are rejected; missing ones fall back."""
    dm = data_message("x", timestamp=-5)
    await push_ignored(server, side, envelope(dataMessage=dm))
    dm = data_message("y")
    del dm["timestamp"]
    event = await push_and_get(server, side, envelope(timestamp=4242, dataMessage=dm))
    assert event.source.message_id == "4242"


async def test_files_removed_when_sink_fails(server, tmp_path):
    """Downloaded files are deleted if the sink raises."""
    server.attachments["a"] = PNG
    client = SignalRpcClient(server.host, server.port, account=ACCOUNT, timeout=2.0)
    signal = SignalSide(
        SignalSettings(account=ACCOUNT), tmp_path / "m", client, send_interval=0
    )
    failed = asyncio.Event()

    async def sink(event):
        """Fail."""
        failed.set()
        raise RuntimeError("sink broken")

    await signal.start(sink)
    await asyncio.wait_for(server.subscribed.wait(), 2)
    dm = data_message("x", attachments=[_att("a")])
    await server.push_envelope(envelope(dataMessage=dm))
    await asyncio.wait_for(failed.wait(), 2)
    await client.drain_notifications()
    assert list(signal.media_dir.iterdir()) == []
    await signal.stop()


async def test_error_texts_mask_numbers(side):
    """Error texts do not contain phone numbers from refs."""
    target = MessageRef(Platform.SIGNAL, GROUP_ID, "1", BOB_NUMBER)
    with pytest.raises(PermanentError) as info:
        await side.edit_message(target, OutgoingMessage(text="x"))
    assert BOB_NUMBER not in str(info.value)
    with pytest.raises(PermanentError) as info:
        await side.send_reaction(
            MessageRef(Platform.SIGNAL, GROUP_ID, "x", BOB_NUMBER), "y"
        )
    assert BOB_NUMBER not in str(info.value)


async def test_proof_required_failure_type(server, side, caplog):
    """A PROOF_REQUIRED_FAILURE result type is transient with >= 300 s."""
    results = {"timestamp": 5, "results": [{"type": "PROOF_REQUIRED_FAILURE"}]}
    server.set_handler("send", lambda p: results)
    with pytest.raises(TransientError) as info:
        await side.send_message(GROUP_ID, OutgoingMessage(text="x"))
    assert info.value.retry_after >= 300
    assert "challenge" in caplog.text


async def test_reaction_slot_per_message(server, side):
    """The account holds one reaction per message: first sender wins."""
    target = MessageRef(Platform.SIGNAL, GROUP_ID, "42", ALICE_UUID)
    assert await side.send_reaction(target, "a", sender_id="1") is True
    # same sender may change its reaction
    assert await side.send_reaction(target, "b", sender_id="1") is True
    # another sender's reaction must be emulated
    assert await side.send_reaction(target, "c", sender_id="2") is False
    # removing a reaction not set natively for that sender
    assert await side.send_reaction(target, "c", remove=True, sender_id="2") is False
    assert len(server.calls("sendReaction")) == 2
    # the holder removes its reaction; the slot is free again
    assert await side.send_reaction(target, "b", remove=True, sender_id="1") is True
    assert server.calls("sendReaction")[-1]["remove"] is True
    assert server.calls("sendReaction")[-1]["emoji"] == "b"
    assert await side.send_reaction(target, "d", sender_id="2") is True


async def test_reaction_slot_released_on_failure(server, side):
    """A failed send does not occupy the slot."""
    target = MessageRef(Platform.SIGNAL, GROUP_ID, "43", ALICE_UUID)
    server.fail_next("sendReaction", -1, "bad")
    with pytest.raises(PermanentError):
        await side.send_reaction(target, "a", sender_id="1")
    assert await side.send_reaction(target, "b", sender_id="2") is True
