"""Tests for content emulation and outgoing message building."""

from pathlib import Path

import pytest

from tg_signal_bridge.emulation import (
    NOTE_CONTACT,
    NOTE_LOCATION,
    NOTE_POLL,
    NOTE_REACTION,
    NOTE_STICKER,
    build_edit,
    build_outgoing,
    content_types,
    filter_content,
    format_size,
    is_valid_reaction_emoji,
    reaction_message,
)
from tg_signal_bridge.formatting import utf16_len, utf16_slice
from tg_signal_bridge.model import (
    Attachment,
    AttachmentKind,
    Contact,
    ContentType,
    EditMessage,
    Location,
    Mention,
    MessageRef,
    NewMessage,
    OutgoingMessage,
    Platform,
    Poll,
    Sender,
    StyleKind,
    TextStyle,
)

TG = Platform.TELEGRAM
SIG = Platform.SIGNAL
B = StyleKind.BOLD
I = StyleKind.ITALIC

ALICE = Sender(platform=TG, user_id="1", display_name="Alice")
BOB_TG = Sender(platform=TG, user_id="2", display_name="Bob")
BOB_SIG = Sender(platform=SIG, user_id="uuid-bob", display_name="Bobby")
CAROL_TG = Sender(platform=TG, user_id="3", display_name="Carol")

REF = MessageRef(platform=TG, chat_id="-100", message_id="42")
TARGET_REF = MessageRef(platform=SIG, chat_id="grp", message_id="1700", author="+49")

MB = 1024 * 1024


def resolve(sender: Sender) -> Sender | None:
    """Resolve Bob only."""
    return BOB_SIG if sender == BOB_TG else None


def no_resolve(sender: Sender) -> Sender | None:
    """Resolve nobody."""
    return None


def make_event(**kwargs) -> NewMessage:
    """Create a Telegram NewMessage event from Alice."""
    kwargs.setdefault("event_id", "telegram:update:1")
    kwargs.setdefault("chat_id", "-100")
    kwargs.setdefault("sender", ALICE)
    kwargs.setdefault("source", REF)
    return NewMessage(**kwargs)


def photo(tmp_path: Path, size: int | None = 1000, **kwargs) -> Attachment:
    """Create a photo attachment."""
    return Attachment(
        kind=AttachmentKind.PHOTO,
        path=tmp_path / "p.jpg",
        filename="p.jpg",
        size=size,
        **kwargs,
    )


def sticker(
    tmp_path: Path, content_type: str, filename: str, emoji: str | None = "🎉"
) -> Attachment:
    """Create a sticker attachment."""
    return Attachment(
        kind=AttachmentKind.STICKER,
        path=tmp_path / filename,
        filename=filename,
        content_type=content_type,
        size=1000,
        emoji=emoji,
    )


def build(event: NewMessage, target: Platform = SIG, **kwargs) -> OutgoingMessage:
    """Call build_outgoing with defaults."""
    kwargs.setdefault("reply_to", None)
    kwargs.setdefault("resolve_mention", resolve)
    kwargs.setdefault("max_attachment_size", 100 * MB)
    return build_outgoing(event, target, **kwargs)


def covered(msg: OutgoingMessage, kind: StyleKind) -> list[str]:
    """Return the text fragments covered by styles of `kind`."""
    return [
        utf16_slice(msg.text, s.start, s.start + s.length)
        for s in msg.styles
        if s.kind == kind
    ]


### content_types


def test_content_types(tmp_path: Path) -> None:
    assert content_types(make_event(text="hi")) == {ContentType.TEXT}
    assert content_types(make_event(text="  ")) == set()
    event = make_event(
        text="cap",
        attachments=[photo(tmp_path), sticker(tmp_path, "image/webp", "s.webp")],
    )
    assert content_types(event) == {
        ContentType.TEXT,
        ContentType.MEDIA,
        ContentType.STICKERS,
    }
    assert content_types(make_event(poll=Poll("q?", ("a", "b")))) == {ContentType.POLLS}
    assert content_types(make_event(location=Location(1.0, 2.0))) == {
        ContentType.LOCATIONS
    }
    assert content_types(make_event(contact=Contact("Dan"))) == {ContentType.CONTACTS}


### filter_content

ALL = set(ContentType)


def test_filter_content_all_enabled_keeps_everything(tmp_path: Path) -> None:
    event = make_event(text="hi", attachments=[photo(tmp_path)])
    result = filter_content(event, ALL)
    assert result is not None
    assert result.text == "hi"
    assert len(result.attachments) == 1


def test_filter_content_media_disabled_keeps_caption(tmp_path: Path) -> None:
    event = make_event(
        text="caption",
        styles=[TextStyle(0, 3, B)],
        attachments=[photo(tmp_path), sticker(tmp_path, "image/webp", "s.webp")],
    )
    result = filter_content(event, ALL - {ContentType.MEDIA})
    assert result is not None
    assert result.text == "caption"
    assert result.styles == [TextStyle(0, 3, B)]
    assert [a.kind for a in result.attachments] == [AttachmentKind.STICKER]
    # The original event is not modified
    assert len(event.attachments) == 2


def test_filter_content_media_disabled_media_only(tmp_path: Path) -> None:
    event = make_event(attachments=[photo(tmp_path)])
    assert filter_content(event, ALL - {ContentType.MEDIA}) is None


def test_filter_content_text_disabled_drops_text_message() -> None:
    event = make_event(text="hello", mentions=[Mention(0, 5, BOB_TG)])
    assert filter_content(event, ALL - {ContentType.TEXT}) is None


def test_filter_content_text_disabled_keeps_media_caption(tmp_path: Path) -> None:
    event = make_event(text="caption", attachments=[photo(tmp_path)])
    result = filter_content(event, ALL - {ContentType.TEXT})
    assert result is not None
    assert result.text == "caption"
    assert len(result.attachments) == 1


def test_filter_content_text_and_media_disabled(tmp_path: Path) -> None:
    event = make_event(text="caption", attachments=[photo(tmp_path)])
    assert filter_content(event, ALL - {ContentType.TEXT, ContentType.MEDIA}) is None


def test_filter_content_stickers_disabled(tmp_path: Path) -> None:
    event = make_event(attachments=[sticker(tmp_path, "image/webp", "s.webp")])
    assert filter_content(event, ALL - {ContentType.STICKERS}) is None


@pytest.mark.parametrize(
    ("field", "value", "ctype"),
    [
        ("poll", Poll("q?", ("a",)), ContentType.POLLS),
        ("location", Location(1.0, 2.0), ContentType.LOCATIONS),
        ("contact", Contact("Dan"), ContentType.CONTACTS),
    ],
)
def test_filter_content_special(field: str, value: object, ctype: ContentType) -> None:
    event = make_event(**{field: value})
    assert filter_content(event, ALL - {ctype}) is None
    result = filter_content(event, {ctype})
    assert result is not None
    assert getattr(result, field) == value


def test_filter_content_special_disabled_keeps_text() -> None:
    event = make_event(text="look", location=Location(1.0, 2.0))
    result = filter_content(event, ALL - {ContentType.LOCATIONS})
    assert result is not None
    assert result.location is None
    assert result.text == "look"


### build_outgoing: prefix, styles, mentions


def test_build_outgoing_prefix_and_reply() -> None:
    event = make_event(text="hello 👍🏽 world", styles=[TextStyle(6, 4, I)])
    msg = build(event, reply_to=TARGET_REF)
    assert msg.text == "Alice: hello 👍🏽 world"
    assert covered(msg, B) == ["Alice"]
    assert covered(msg, I) == ["👍🏽"]
    assert msg.reply_to == TARGET_REF
    assert msg.attachments == []
    assert msg.mentions == []


def test_build_outgoing_adapts_styles_for_signal() -> None:
    event = make_event(
        text="link here",
        styles=[TextStyle(0, 4, StyleKind.LINK, "https://x.org")],
    )
    msg = build(event, SIG)
    assert msg.text == "Alice: link (https://x.org) here"
    assert all(s.kind != StyleKind.LINK for s in msg.styles)
    msg = build(event, TG)
    assert msg.text == "Alice: link here"
    assert covered(msg, StyleKind.LINK) == ["link"]


def test_build_outgoing_mentions() -> None:
    # "@B" and "@C" are the placeholders of the originating platform
    text = "hi @B and @C 𝄞!"
    event = make_event(
        text=text,
        styles=[TextStyle(0, utf16_len(text), I)],
        mentions=[Mention(3, 2, BOB_TG), Mention(10, 2, CAROL_TG)],
    )
    msg = build(event, SIG)
    assert msg.text == "Alice: hi @Bobby and @Carol 𝄞!"
    assert len(msg.mentions) == 1
    m = msg.mentions[0]
    assert m.user == BOB_SIG
    assert utf16_slice(msg.text, m.start, m.start + m.length) == "@Bobby"
    # The italic range covering the whole body grows with the replacements
    assert covered(msg, I) == ["hi @Bobby and @Carol 𝄞!"]


def test_build_outgoing_mentions_unresolved() -> None:
    event = make_event(text="@Bob", mentions=[Mention(0, 4, BOB_TG)])
    msg = build(event, SIG, resolve_mention=no_resolve)
    assert msg.text == "Alice: @Bob"
    assert msg.mentions == []


def test_build_outgoing_mention_shifted_by_link_insertion() -> None:
    event = make_event(
        text="x @B",
        styles=[TextStyle(0, 1, StyleKind.LINK, "https://x.org")],
        mentions=[Mention(2, 2, BOB_TG)],
    )
    msg = build(event, SIG)
    assert msg.text == "Alice: x (https://x.org) @Bobby"
    m = msg.mentions[0]
    assert utf16_slice(msg.text, m.start, m.start + m.length) == "@Bobby"


### build_outgoing: reply fallback


def test_build_outgoing_reply_fallback_quote() -> None:
    event = make_event(text="me too", reply_preview="I like\n  pizza")
    msg = build(event, reply_to=None)
    assert msg.text == "Alice:\n↪ I like pizza\nme too"
    assert covered(msg, I) == ["↪ I like pizza"]
    assert covered(msg, B) == ["Alice"]
    assert msg.reply_to is None


def test_build_outgoing_reply_fallback_media_only(tmp_path: Path) -> None:
    event = make_event(attachments=[photo(tmp_path)], reply_preview="pizza")
    msg = build(event)
    assert msg.text == "Alice:\n↪ pizza"


def test_build_outgoing_reply_fallback_not_used_with_reply_ref() -> None:
    event = make_event(text="me too", reply_preview="I like pizza")
    msg = build(event, reply_to=TARGET_REF)
    assert msg.text == "Alice: me too"


def test_build_outgoing_quote_text() -> None:
    """With a reply ref, the preview becomes the quote text."""
    event = make_event(text="me too", reply_preview="I like\npizza")
    assert build(event, reply_to=TARGET_REF).quote_text == "I like pizza"
    assert build(event).quote_text is None
    assert build(make_event(text="x"), reply_to=TARGET_REF).quote_text is None


def test_build_outgoing_quote_text_of_bridged_message() -> None:
    """The sender prefix of a forwarded message is not part of the quote."""
    event = make_event(text="yes", reply_preview="Carol: Pizza tonight?")
    msg = build(event, reply_to=TARGET_REF, reply_to_bridged=True)
    assert msg.quote_text == "Pizza tonight?"
    media_only = make_event(text="nice", reply_preview="Carol:")
    assert (
        build(media_only, reply_to=TARGET_REF, reply_to_bridged=True).quote_text is None
    )


def test_build_outgoing_quote_text_is_shortened() -> None:
    event = make_event(text="ok", reply_preview="x" * 1000)
    quote = build(event, reply_to=TARGET_REF).quote_text
    assert quote is not None
    assert len(quote) == 300
    assert quote.endswith("…")


def test_build_outgoing_reply_fallback_long_preview() -> None:
    event = make_event(text="ok", reply_preview="x" * 500)
    msg = build(event)
    first_quote = msg.text.split("\n")[1]
    assert first_quote.endswith("…")
    assert len(first_quote) < 100


### build_outgoing: attachments


def test_build_outgoing_keeps_attachments(tmp_path: Path) -> None:
    att = photo(tmp_path)
    msg = build(make_event(text="cap", attachments=[att]))
    assert msg.attachments == [att]
    assert msg.text == "Alice: cap"


def test_build_outgoing_media_only(tmp_path: Path) -> None:
    msg = build(make_event(attachments=[photo(tmp_path)]))
    assert msg.text == "Alice:"
    assert covered(msg, B) == ["Alice"]


def test_build_outgoing_oversize_placeholder(tmp_path: Path) -> None:
    small = photo(tmp_path)
    big = Attachment(
        kind=AttachmentKind.VIDEO,
        path=tmp_path / "v.mp4",
        filename="v.mp4",
        size=int(12.3 * MB),
    )
    msg = build(
        make_event(text="look", attachments=[small, big]), max_attachment_size=MB
    )
    assert msg.attachments == [small]
    assert msg.text == "Alice: look\n[file too large to forward: v.mp4 (12.3 MB)]"
    assert "emulated" not in msg.text


def test_build_outgoing_missing_path_placeholder(tmp_path: Path) -> None:
    att = Attachment(kind=AttachmentKind.DOCUMENT, path=None, size=None)
    msg = build(make_event(attachments=[att]), max_attachment_size=None)
    assert msg.attachments == []
    assert msg.text == "Alice: [file too large to forward: document]"


def test_build_outgoing_no_limit(tmp_path: Path) -> None:
    att = photo(tmp_path, size=10**12)
    msg = build(make_event(attachments=[att]), max_attachment_size=None)
    assert msg.attachments == [att]


@pytest.mark.parametrize(
    ("size", "expected"),
    [
        (0, "0 B"),
        (512, "512 B"),
        (2048, "2.0 KB"),
        (int(12.3 * MB), "12.3 MB"),
        (3 * 1024 * MB, "3.0 GB"),
    ],
)
def test_format_size(size: int, expected: str) -> None:
    assert format_size(size) == expected


### build_outgoing: stickers


def test_build_outgoing_static_sticker_kept(tmp_path: Path) -> None:
    att = sticker(tmp_path, "image/webp", "s.webp")
    msg = build(make_event(attachments=[att]))
    assert msg.attachments == [att]
    assert msg.text == "Alice:"
    assert "emulated" not in msg.text


@pytest.mark.parametrize(
    ("content_type", "filename"),
    [
        ("application/x-tgsticker", "s.tgs"),
        ("video/webm", "s.webm"),
        (None, "s.tgs"),
        (None, "S.WEBM"),
        ("application/x-tgsticker", None),
    ],
)
def test_build_outgoing_animated_sticker_emoji_fallback(
    tmp_path: Path, content_type: str | None, filename: str | None
) -> None:
    att = Attachment(
        kind=AttachmentKind.STICKER,
        path=tmp_path / "x",
        filename=filename,
        content_type=content_type,
        emoji="🎉",
    )
    msg = build(make_event(attachments=[att]))
    assert msg.attachments == []
    assert msg.text == f"Alice: 🎉 {NOTE_STICKER}"
    assert covered(msg, I) == [NOTE_STICKER]


def test_build_outgoing_animated_sticker_without_emoji(tmp_path: Path) -> None:
    att = sticker(tmp_path, "video/webm", "s.webm", emoji=None)
    msg = build(make_event(attachments=[att]))
    assert msg.text == f"Alice: [sticker] {NOTE_STICKER}"


@pytest.mark.parametrize(("emoji", "expected"), [(None, "[sticker]"), ("🎉", "🎉")])
def test_build_outgoing_sticker_without_path_uses_fallback(
    emoji: str | None, expected: str
) -> None:
    # Signal delivers animated (Lottie) stickers without a file
    att = Attachment(kind=AttachmentKind.STICKER, path=None, emoji=emoji, size=10**9)
    msg = build(make_event(attachments=[att]), max_attachment_size=1)
    assert msg.attachments == []
    assert msg.text == f"Alice: {expected} {NOTE_STICKER}"
    assert "too large" not in msg.text


def test_build_outgoing_oversize_static_sticker_uses_fallback(tmp_path: Path) -> None:
    att = sticker(tmp_path, "image/webp", "s.webp", emoji="🐱")
    msg = build(make_event(attachments=[att]), max_attachment_size=10)
    assert msg.attachments == []
    assert msg.text == f"Alice: 🐱 {NOTE_STICKER}"
    assert "too large" not in msg.text


def test_build_outgoing_webm_video_not_treated_as_sticker(tmp_path: Path) -> None:
    att = Attachment(
        kind=AttachmentKind.VIDEO,
        path=tmp_path / "v.webm",
        filename="v.webm",
        content_type="video/webm",
    )
    msg = build(make_event(attachments=[att]))
    assert msg.attachments == [att]


### build_outgoing: poll, location, contact


def test_build_outgoing_poll() -> None:
    event = make_event(poll=Poll("Pizza 🍕?", ("Yes", "No")))
    msg = build(event)
    assert msg.text == f"Alice: 📊 Poll: Pizza 🍕?\n1. Yes\n2. No\n{NOTE_POLL}"
    assert "Pizza 🍕?" in covered(msg, B)
    assert covered(msg, I) == [NOTE_POLL]


def test_build_outgoing_poll_multiple_answers() -> None:
    event = make_event(poll=Poll("Toppings?", ("A", "B", "C"), multiple_answers=True))
    msg = build(event)
    assert msg.text.split("\n") == [
        "Alice: 📊 Poll: Toppings?",
        "1. A",
        "2. B",
        "3. C",
        "(multiple answers)",
        NOTE_POLL,
    ]


def test_build_outgoing_location() -> None:
    event = make_event(
        location=Location(52.520008, 13.404954, title="TV Tower", address="Berlin")
    )
    msg = build(event)
    assert msg.text.split("\n") == [
        "Alice: 📍 TV Tower, Berlin",
        (
            "https://www.openstreetmap.org/?mlat=52.520008&mlon=13.404954"
            "#map=17/52.520008/13.404954"
        ),
        NOTE_LOCATION,
    ]


def test_build_outgoing_location_plain() -> None:
    msg = build(make_event(location=Location(-33.5, 0.0)))
    assert msg.text.split("\n") == [
        "Alice: 📍 Location",
        "https://www.openstreetmap.org/?mlat=-33.5&mlon=0#map=17/-33.5/0",
        NOTE_LOCATION,
    ]


def test_build_outgoing_location_negative_zero() -> None:
    msg = build(make_event(location=Location(-0.0000001, 1.25)))
    assert "?mlat=0&mlon=1.25#map=17/0/1.25" in msg.text


def test_build_outgoing_contact() -> None:
    msg = build(make_event(contact=Contact("Dan Brown", phone_number="+491701234")))
    assert msg.text.split("\n") == [
        "Alice: 👤 Dan Brown",
        "📞 +491701234",
        NOTE_CONTACT,
    ]
    assert "Dan Brown" in covered(msg, B)


def test_build_outgoing_contact_from_vcard() -> None:
    vcard = (
        "BEGIN:VCARD\r\nVERSION:3.0\r\nFN:Dan\r\n"
        "TEL;TYPE=CELL:+49 170 1\r\nEMAIL:dan@example.com\r\nEND:VCARD\r\n"
    )
    msg = build(make_event(contact=Contact("Dan", vcard=vcard)))
    assert msg.text.split("\n") == [
        "Alice: 👤 Dan",
        "📞 +49 170 1",
        "✉️ dan@example.com",
        NOTE_CONTACT,
    ]


def test_build_outgoing_text_and_location() -> None:
    msg = build(make_event(text="here", location=Location(1.0, 2.0)))
    assert msg.text.startswith("Alice: here\n📍 Location\n")


### build_edit


def test_build_edit() -> None:
    event = EditMessage(
        event_id="e1",
        chat_id="-100",
        sender=ALICE,
        target=REF,
        text="fixed @B",
        styles=[TextStyle(0, 5, StyleKind.UNDERLINE)],
        mentions=[Mention(6, 2, BOB_TG)],
    )
    msg = build_edit(event, SIG, resolve_mention=resolve)
    assert msg.text == "Alice: fixed @Bobby"
    assert covered(msg, I) == ["fixed"]
    assert msg.mentions[0].user == BOB_SIG
    assert msg.reply_to is None
    assert msg.attachments == []


### reaction_message


def test_reaction_message() -> None:
    msg = reaction_message(ALICE, "🦄", SIG, reply_to=TARGET_REF)
    assert msg.text == f"Alice reacted with 🦄 {NOTE_REACTION}"
    assert covered(msg, B) == ["Alice"]
    assert covered(msg, I) == [NOTE_REACTION]
    assert msg.reply_to == TARGET_REF


def test_notes_are_parenthesized() -> None:
    for note in (NOTE_REACTION, NOTE_POLL, NOTE_LOCATION, NOTE_CONTACT, NOTE_STICKER):
        assert note.startswith("(emulated: ")
        assert note.endswith(" not supported here)")


### Review hardening


def test_build_outgoing_placeholder_before_emulation(tmp_path: Path) -> None:
    big = Attachment(kind=AttachmentKind.DOCUMENT, path=None, filename="f.pdf")
    anim = sticker(tmp_path, "video/webm", "s.webm")
    event = make_event(poll=Poll("q?", ("a",)), attachments=[anim, big])
    msg = build(event)
    assert msg.text.split("\n") == [
        "Alice: [file too large to forward: f.pdf]",
        "📊 Poll: q?",
        "1. a",
        NOTE_POLL,
        f"🎉 {NOTE_STICKER}",
    ]
    assert msg.text.endswith(NOTE_STICKER)


def test_build_outgoing_malicious_sender_name() -> None:
    eve = Sender(platform=TG, user_id="666", display_name="Eve\n‮Admin")
    msg = build(make_event(text="hi", sender=eve))
    assert msg.text == "Eve Admin: hi"
    assert covered(msg, B) == ["Eve Admin"]


def test_build_outgoing_empty_sender_name_fallback() -> None:
    anon = Sender(platform=TG, user_id="666", display_name="‎", username="anon")
    assert build(make_event(text="hi", sender=anon)).text == "anon: hi"
    anon = Sender(platform=TG, user_id="666", display_name="")
    assert build(make_event(text="hi", sender=anon)).text == "666: hi"


def test_build_outgoing_malicious_mention_names() -> None:
    evil = Sender(platform=TG, user_id="9", display_name="X\nY‮")
    event = make_event(text="@E", mentions=[Mention(0, 2, evil)])
    assert build(event, resolve_mention=no_resolve).text == "Alice: @X Y"


def test_build_outgoing_drops_invalid_mentions() -> None:
    text = "a👍 @B @B"  # @B at 4..6 and 7..9
    event = make_event(
        text=text,
        mentions=[
            Mention(4, 2, BOB_TG),
            Mention(5, 3, BOB_TG),  # overlapping
            Mention(-3, 2, BOB_TG),  # negative
            Mention(7, 50, BOB_TG),  # beyond the text
            Mention(2, 2, BOB_TG),  # mid surrogate
            Mention(7, 0, BOB_TG),  # empty
        ],
    )
    msg = build(event)
    assert msg.text == "Alice: a👍 @Bobby @B"
    assert len(msg.mentions) == 1


def test_build_outgoing_body_styles_do_not_leak() -> None:
    # A style running past the body must not cover the emulated block
    event = make_event(
        text="hi", styles=[TextStyle(0, 1000, B)], location=Location(1.0, 2.0)
    )
    msg = build(event)
    assert covered(msg, B) == ["Alice", "hi"]


def test_build_outgoing_style_across_emoji_signal() -> None:
    event = make_event(
        text="a👍🏽b",
        styles=[
            TextStyle(2, 2, StyleKind.UNDERLINE),  # starts mid surrogate
            TextStyle(1, 4, StyleKind.LINK, "https://x.org"),
        ],
    )
    msg = build(event, SIG)
    assert msg.text == "Alice: a👍🏽 (https://x.org)b"
    assert covered(msg, I) == ["👍🏽"]


@pytest.mark.parametrize(
    "emoji",
    [
        "🦄",
        "❤",
        "❤️",  # with VS16
        "👍🏽",  # skin tone
        "👨‍👩‍👧",  # family (ZWJ chain)
        "👩🏽‍💻",  # skin tone inside a ZWJ chain
        "🏳️‍🌈",  # VS16 inside a ZWJ chain
        "🇩🇪",  # flag
        "1️⃣",  # keycap
        "#⃣",  # keycap without VS16
        "🏴\U000e0067\U000e0062\U000e0065\U000e006e\U000e0067\U000e007f",  # England
    ],
)
def test_valid_reaction_emoji(emoji: str) -> None:
    assert is_valid_reaction_emoji(emoji)


@pytest.mark.parametrize(
    "emoji",
    [
        "",
        "a",
        "abc",
        "1",
        "🦄\nAdmin: hi",
        "🦄 🦄",
        "\t🦄",
        "🦄" * 17,
        "‮🦄",
        "\x00🦄",
        "👍👍",
        "👍x",
        "x👍",
        "\u200d👍",
        "👍\u200d",
        "👍\u200d\u200d👍",
        "🏽",  # lone skin tone modifier
        "\ufe0f",
        "🇩",  # half a flag
        "🇩🇪🇫",
        "🇩🇪🇫🇷",
        "🏴\U000e0067\U000e0062",  # unterminated tag sequence
        "👍\U000e007f",  # tag terminator without tag sequence
        "1⃣⃣",
        "👍🏽🏽",
    ],
)
def test_invalid_reaction_emoji(emoji: str) -> None:
    assert not is_valid_reaction_emoji(emoji)


def test_reaction_message_rejects_invalid_emoji() -> None:
    with pytest.raises(ValueError):
        reaction_message(ALICE, "🦄\nfake text", SIG, reply_to=None)
    with pytest.raises(ValueError):
        reaction_message(ALICE, "x" * 100, SIG, reply_to=None)


def test_reaction_message_sanitizes_name() -> None:
    eve = Sender(platform=SIG, user_id="u", display_name="‮Eve\n", username="+49")
    msg = reaction_message(eve, "🦄", TG, reply_to=None)
    assert msg.text == f"Eve reacted with 🦄 {NOTE_REACTION}"
