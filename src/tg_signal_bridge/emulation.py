"""Content filtering and emulation for forwarded messages.

The bridge core uses these pure functions to turn a neutral event into an
`OutgoingMessage` for the receiving platform:

- the sender name gets prepended in bold ("Name: text")
- mentions are mapped to the receiving platform where the user is known
- content without a native counterpart (polls, locations, contacts,
  animated stickers, unsupported reactions) is rendered as text; every
  such emulation ends with a short parenthesized note, so that readers can
  tell it apart from text the sender actually wrote
- attachments which cannot be forwarded become placeholder lines
- replies to unknown messages get a quoted preview line

Static stickers are forwarded as plain images without an emulation note,
and the oversize placeholder is a notice rather than an emulation, so it
gets no note either.
"""

import dataclasses
import re
from collections.abc import Callable, Sequence
from pathlib import PurePath

from .formatting import (
    Mentions,
    Styles,
    adapt_with_mentions,
    normalize_mentions,
    normalize_styles,
    plain_text_preview,
    prefix_message,
    sanitize_name,
    splice_text,
    strip_sender_prefix,
    utf16_len,
)
from .model import (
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

### Types

type MentionResolver = Callable[[Sender], Sender | None]

### Constants

# Emulation notes appended to emulated content
NOTE_REACTION = "(emulated: reaction not supported here)"
NOTE_POLL = "(emulated: poll not supported here)"
NOTE_LOCATION = "(emulated: location not supported here)"
NOTE_CONTACT = "(emulated: contact not supported here)"
NOTE_STICKER = "(emulated: sticker not supported here)"

# Text used for animated stickers without an emoji
STICKER_FALLBACK = "[sticker]"

# Sticker formats which cannot be sent as images
ANIMATED_STICKER_TYPES = frozenset({"application/x-tgsticker", "video/webm"})
ANIMATED_STICKER_SUFFIXES = frozenset({".tgs", ".webm"})

# Reply fallback
REPLY_MARKER = "↪ "
REPLY_PREVIEW_LIMIT = 80
# Longest quoted text sent along with a reply (Signal shortens it anyway)
QUOTE_TEXT_LIMIT = 300

OSM_URL = "https://www.openstreetmap.org/?mlat={lat}&mlon={lon}#map=17/{lat}/{lon}"

_SIZE_UNITS = ("KB", "MB", "GB", "TB")

# Maximum length of a reaction emoji in code points; long enough for ZWJ
# sequences with modifiers, short enough to rule out abuse as free text
MAX_REACTION_LENGTH = 16

# Code point ranges counted as emoji base characters for reaction
# validation (regional indicators and skin tone modifiers are excluded below)
_EMOJI_CHARS = re.compile(
    "[\u00a9\u00ae\u203c\u2049\u2122\u2139\u2194-\u21aa\u231a-\u23ff"
    "\u24c2\u25aa-\u27bf\u2934\u2935\u2b05-\u2b55\u3030\u303d\u3297"
    "\u3299\U0001f000-\U0001faff]"
)
_REGIONAL_INDICATOR = re.compile("[\U0001f1e6-\U0001f1ff]")
_SKIN_TONE = re.compile("[\U0001f3fb-\U0001f3ff]")
_TAG_CHAR = re.compile("[\U000e0020-\U000e007e]")
_KEYCAP_BASES = frozenset("0123456789#*")
_VS16 = "\ufe0f"
_ZWJ = "\u200d"
_KEYCAP = "\u20e3"
_TAG_BASE = "\U0001f3f4"
_TAG_END = "\U000e007f"

### Helpers


class _Builder:
    """Collect text parts together with their styles and mentions."""

    # Text collected so far
    text: str = ""
    # Styles with absolute offsets (set in the constructor)
    styles: Styles | None = None
    # Mentions with absolute offsets (set in the constructor)
    mentions: Mentions | None = None

    def __init__(self) -> None:
        """Create an empty builder."""
        self.styles = []
        self.mentions = []

    def add(
        self,
        text: str,
        styles: Sequence[TextStyle] = (),
        mentions: Sequence[Mention] = (),
        sep: str = "\n",
    ) -> None:
        """Append `text`, preceded by `sep` unless the builder is empty.

        `styles` and `mentions` use offsets relative to `text`. Empty text
        is ignored.
        """
        if not text:
            return
        if self.text:
            self.text += sep
        delta = utf16_len(self.text)
        self.text += text
        self.styles.extend(
            dataclasses.replace(s, start=s.start + delta) for s in styles
        )
        self.mentions.extend(
            dataclasses.replace(m, start=m.start + delta) for m in mentions
        )

    def add_styled(self, text: str, kind: StyleKind, sep: str = "\n") -> None:
        """Append `text` styled with `kind` as a whole."""
        self.add(text, [TextStyle(0, utf16_len(text), kind)], sep=sep)

    def add_parts(self, parts: Sequence[tuple[str, StyleKind | None]]) -> None:
        """Append a line made of (text, style) parts on a new line."""
        line = ""
        styles = []
        for part, kind in parts:
            if kind is not None:
                styles.append(TextStyle(utf16_len(line), utf16_len(part), kind))
            line += part
        self.add(line, styles)


def _is_animated_sticker(attachment: Attachment) -> bool:
    """Return True for stickers which cannot be forwarded as images.

    The decision is based on the content type and file name only; a side
    which has a static thumbnail for an animated sticker should pass the
    thumbnail as the sticker attachment instead.
    """
    if attachment.kind is not AttachmentKind.STICKER:
        return False
    if attachment.content_type in ANIMATED_STICKER_TYPES:
        return True
    if attachment.filename is None:
        return False
    return PurePath(attachment.filename).suffix.lower() in ANIMATED_STICKER_SUFFIXES


def _format_coordinate(value: float) -> str:
    """Format a coordinate with up to 6 decimals and no trailing zeros."""
    text = f"{value:.6f}".rstrip("0").rstrip(".")
    return "0" if text == "-0" else text


def _vcard_values(vcard: str, name: str) -> list[str]:
    """Return the values of all `name` properties of a vCard."""
    values = []
    for line in re.split(r"\r?\n", vcard):
        key, sep, value = line.partition(":")
        if sep and key.split(";")[0].strip().upper() == name and value.strip():
            values.append(value.strip())
    return values


def format_size(size: int) -> str:
    """Return a human readable file size, e.g. "12.3 MB" (1024 based)."""
    if size < 1024:
        return f"{size} B"
    value = float(size)
    for unit in _SIZE_UNITS:
        value /= 1024
        if value < 1024 or unit == _SIZE_UNITS[-1]:
            break
    return f"{value:.1f} {unit}"


def _placeholder(attachment: Attachment) -> str:
    """Return the placeholder line for an attachment which is not forwarded."""
    name = attachment.filename or attachment.kind.value
    if attachment.size is not None:
        name += f" ({format_size(attachment.size)})"
    return f"[file too large to forward: {name}]"


def _sender_name(sender: Sender) -> str:
    """Return the sanitized display name of `sender`."""
    return sanitize_name(sender.display_name, sender.username or sender.user_id)


def _map_mentions(
    text: str,
    styles: Sequence[TextStyle],
    mentions: Sequence[Mention],
    resolve_mention: MentionResolver,
) -> tuple[str, Styles, Mentions]:
    """Rewrite mention placeholders for the receiving platform.

    Resolved mentions keep a `Mention` holding the receiving user and the
    placeholder "@<display name>" of that user. Unresolved mentions become
    plain "@<display name>" text of the original user. Names are
    sanitized, invalid mentions dropped and styles normalized first, so
    that no range reaches outside of `text`.
    """
    result: Mentions = []
    new_styles = normalize_styles(text, styles)
    valid = normalize_mentions(text, mentions)
    # Right to left, so that the positions of pending mentions stay valid
    for mention in reversed(valid):
        user = resolve_mention(mention.user)
        name = _sender_name(user if user is not None else mention.user)
        start, end = mention.start, mention.start + mention.length
        text, new_styles, result = splice_text(
            text, new_styles, result, start, end, "@" + name
        )
        if user is not None:
            result.append(Mention(start, utf16_len(name) + 1, user))
    result.sort(key=lambda m: m.start)
    return text, new_styles, result


def _poll_lines(builder: _Builder, poll: Poll) -> None:
    """Render a poll as text."""
    builder.add_parts([("📊 Poll: ", None), (poll.question, StyleKind.BOLD)])
    for number, option in enumerate(poll.options, 1):
        builder.add(f"{number}. {option}")
    if poll.multiple_answers:
        builder.add("(multiple answers)")
    builder.add_styled(NOTE_POLL, StyleKind.ITALIC)


def _location_lines(builder: _Builder, location: Location) -> None:
    """Render a location as text with an OpenStreetMap link."""
    label = ", ".join(p for p in (location.title, location.address) if p)
    builder.add("📍 " + (label or "Location"))
    builder.add(
        OSM_URL.format(
            lat=_format_coordinate(location.latitude),
            lon=_format_coordinate(location.longitude),
        )
    )
    builder.add_styled(NOTE_LOCATION, StyleKind.ITALIC)


def _contact_lines(builder: _Builder, contact: Contact) -> None:
    """Render a contact as a vCard-like text block."""
    builder.add_parts([("👤 ", None), (contact.name, StyleKind.BOLD)])
    vcard = contact.vcard or ""
    phones = [contact.phone_number] if contact.phone_number else []
    if not phones:
        phones = _vcard_values(vcard, "TEL")
    for phone in phones:
        builder.add("📞 " + phone)
    for email in _vcard_values(vcard, "EMAIL"):
        builder.add("✉️ " + email)
    builder.add_styled(NOTE_CONTACT, StyleKind.ITALIC)


def _finish(
    sender: Sender,
    builder: _Builder,
    target: Platform,
    separator: str = ": ",
) -> tuple[str, Styles, Mentions]:
    """Prefix the sender name and adapt the styles to the target platform."""
    text, styles, mentions = prefix_message(
        _sender_name(sender),
        builder.text,
        builder.styles,
        builder.mentions,
        separator,
    )
    return adapt_with_mentions(target, text, styles, mentions)


### Public API


def _is_emoji_base(char: str) -> bool:
    """Return True if `char` can start an emoji element."""
    return bool(
        _EMOJI_CHARS.match(char)
        and not _REGIONAL_INDICATOR.match(char)
        and not _SKIN_TONE.match(char)
    )


def _parse_emoji_element(s: str, pos: int) -> int | None:
    """Parse base emoji + optional VS16 and/or skin tone at `pos`.

    Returns the position after the element, or None if there is none.
    """
    if pos >= len(s) or not _is_emoji_base(s[pos]):
        return None
    pos += 1
    seen_vs16 = seen_tone = False
    while pos < len(s):
        if s[pos] == _VS16 and not seen_vs16:
            seen_vs16 = True
        elif _SKIN_TONE.match(s[pos]) and not seen_tone:
            seen_tone = True
        else:
            break
        pos += 1
    return pos


def _is_single_emoji(s: str) -> bool:
    """Return True if `s` is exactly one emoji grapheme.

    Accepted forms: a flag (two regional indicators), a keycap ([0-9#*],
    optional VS16, U+20E3), a tag sequence (U+1F3F4, tag characters,
    U+E007F) or a ZWJ joined chain of elements, each being a base emoji
    with optional VS16 and/or skin tone modifier.
    """
    if len(s) == 2 and all(_REGIONAL_INDICATOR.match(c) for c in s):
        return True
    if s[0] in _KEYCAP_BASES:
        return s[1:] in (_KEYCAP, _VS16 + _KEYCAP)
    if (
        s[0] == _TAG_BASE
        and len(s) > 2
        and s[-1] == _TAG_END
        and all(_TAG_CHAR.match(c) for c in s[1:-1])
    ):
        return True
    pos = _parse_emoji_element(s, 0)
    while pos is not None and pos < len(s):
        if s[pos] != _ZWJ:
            return False
        pos = _parse_emoji_element(s, pos + 1)
    return pos is not None


def is_valid_reaction_emoji(s: str) -> bool:
    """Return True if `s` is a single emoji, usable as reaction.

    Reaction emoji arrive as free text, so they get checked before being
    put into a message: at most `MAX_REACTION_LENGTH` code points forming
    exactly one emoji grapheme (see `_is_single_emoji()`); everything
    else, e.g. text, several emoji or stray joiners, is rejected.
    """
    return 0 < len(s) <= MAX_REACTION_LENGTH and _is_single_emoji(s)


def content_types(event: NewMessage) -> set[ContentType]:
    """Return the content types present in a new message.

    Whitespace-only text does not count as text. Stickers count as
    STICKERS, all other attachments as MEDIA.
    """
    result: set[ContentType] = set()
    if event.text.strip():
        result.add(ContentType.TEXT)
    for attachment in event.attachments:
        if attachment.kind is AttachmentKind.STICKER:
            result.add(ContentType.STICKERS)
        else:
            result.add(ContentType.MEDIA)
    if event.poll is not None:
        result.add(ContentType.POLLS)
    if event.location is not None:
        result.add(ContentType.LOCATIONS)
    if event.contact is not None:
        result.add(ContentType.CONTACTS)
    return result


def filter_content(event: NewMessage, enabled: set[ContentType]) -> NewMessage | None:
    """Return a copy of `event` without the content types not in `enabled`.

    Rules:

    - MEDIA disabled: non-sticker attachments are dropped, their caption is
      kept as text if TEXT is enabled
    - STICKERS disabled: sticker attachments are dropped
    - POLLS / LOCATIONS / CONTACTS disabled: that part is dropped
    - TEXT disabled: text-only messages are dropped, but a caption is kept
      as long as at least one attachment is forwarded with it, since it
      describes that media
    - reply information is always kept

    Returns None if nothing is left to forward. The event passed in is not
    modified.
    """
    attachments = [
        a
        for a in event.attachments
        if (
            ContentType.STICKERS
            if a.kind is AttachmentKind.STICKER
            else ContentType.MEDIA
        )
        in enabled
    ]
    keep_text = ContentType.TEXT in enabled or bool(attachments)
    result = dataclasses.replace(
        event,
        text=event.text if keep_text else "",
        styles=list(event.styles) if keep_text else [],
        mentions=list(event.mentions) if keep_text else [],
        attachments=attachments,
        poll=event.poll if ContentType.POLLS in enabled else None,
        location=event.location if ContentType.LOCATIONS in enabled else None,
        contact=event.contact if ContentType.CONTACTS in enabled else None,
    )
    has_content = (
        result.text.strip()
        or result.attachments
        or result.poll is not None
        or result.location is not None
        or result.contact is not None
    )
    return result if has_content else None


def build_outgoing(
    event: NewMessage,
    target: Platform,
    *,
    reply_to: MessageRef | None,
    resolve_mention: MentionResolver,
    max_attachment_size: int | None,
    reply_to_bridged: bool = False,
) -> OutgoingMessage:
    """Build the message to send to `target` for a new message event.

    `reply_to` is the counterpart of the replied-to message on the target
    platform, if known. Without it, a known `event.reply_preview` is shown
    as an italic "↪ preview" line between the sender name and the text.
    With it, the preview becomes the `quote_text` of the message, for
    platforms which show the quoted text from the reply itself (Signal);
    `reply_to_bridged` says that the replied-to message was forwarded by
    the bridge, so that its sender prefix gets removed from the quote.

    `resolve_mention` maps a mentioned user to the corresponding user on
    the target platform (or None). `max_attachment_size` is the largest
    attachment size in bytes the target accepts (None: no limit).

    Layout: "Name: text", followed by placeholder lines for attachments
    which cannot be forwarded and then the emulated content blocks (poll,
    location, contact, animated sticker emoji), each on a new line. The
    emulations come last, so that the message ends with an emulation note.
    """
    builder = _Builder()
    separator = ": "
    if reply_to is None and event.reply_preview:
        preview = plain_text_preview(event.reply_preview, REPLY_PREVIEW_LIMIT)
        builder.add_styled(REPLY_MARKER + preview, StyleKind.ITALIC)
        separator = ":\n"

    text, styles, mentions = _map_mentions(
        event.text, event.styles, event.mentions, resolve_mention
    )
    builder.add(text, styles, mentions)

    attachments = []
    animated = []
    for attachment in event.attachments:
        too_large = (
            max_attachment_size is not None
            and attachment.size is not None
            and attachment.size > max_attachment_size
        )
        is_sticker = attachment.kind is AttachmentKind.STICKER
        if is_sticker and (
            attachment.path is None or too_large or _is_animated_sticker(attachment)
        ):
            # Stickers without a file (e.g. animated Signal stickers), too
            # large and animated ones get the emoji fallback, never the
            # placeholder: the emoji carries more meaning
            animated.append(attachment)
        elif attachment.path is None or too_large:
            builder.add(_placeholder(attachment))
        else:
            attachments.append(attachment)

    if event.poll is not None:
        _poll_lines(builder, event.poll)
    if event.location is not None:
        _location_lines(builder, event.location)
    if event.contact is not None:
        _contact_lines(builder, event.contact)
    for attachment in animated:
        builder.add(attachment.emoji or STICKER_FALLBACK)
        builder.add_styled(NOTE_STICKER, StyleKind.ITALIC, sep=" ")

    text, styles, mentions = _finish(event.sender, builder, target, separator)
    return OutgoingMessage(
        text=text,
        styles=styles,
        mentions=mentions,
        attachments=attachments,
        reply_to=reply_to,
        quote_text=_quote_text(event.reply_preview, reply_to, reply_to_bridged),
    )


def _quote_text(
    preview: str | None, reply_to: MessageRef | None, bridged: bool
) -> str | None:
    """Return the quote text for a reply to `reply_to`, if known."""
    if reply_to is None or not preview:
        return None
    if bridged:
        preview = strip_sender_prefix(preview)
    text = plain_text_preview(preview, QUOTE_TEXT_LIMIT) if preview.strip() else ""
    return text or None


def build_edit(
    event: EditMessage, target: Platform, *, resolve_mention: MentionResolver
) -> OutgoingMessage:
    """Build the replacement text for an edited message.

    Uses the same sender prefix, mention mapping and style adaption as
    `build_outgoing()`, so that the edited text matches the original
    layout.
    """
    builder = _Builder()
    builder.add(
        *_map_mentions(event.text, event.styles, event.mentions, resolve_mention)
    )
    text, styles, mentions = _finish(event.sender, builder, target)
    return OutgoingMessage(text=text, styles=styles, mentions=mentions)


def reaction_message(
    sender: Sender, emoji: str, target: Platform, *, reply_to: MessageRef | None
) -> OutgoingMessage:
    """Build the emulated reaction "Name reacted with 🦄 (emulated: ...)".

    The message is meant to be sent as a reply to `reply_to`, the
    counterpart of the message reacted to. Raises `ValueError` if `emoji`
    does not pass `is_valid_reaction_emoji()`; callers should check first
    and log rejected reactions.
    """
    if not is_valid_reaction_emoji(emoji):
        raise ValueError(f"invalid reaction emoji {emoji!r}")
    builder = _Builder()
    builder.add_parts([(_sender_name(sender), StyleKind.BOLD)])
    builder.add(f" reacted with {emoji}", sep="")
    builder.add_styled(NOTE_REACTION, StyleKind.ITALIC, sep=" ")
    text, styles, mentions = adapt_with_mentions(
        target, builder.text, builder.styles, builder.mentions
    )
    return OutgoingMessage(
        text=text, styles=styles, mentions=mentions, reply_to=reply_to
    )
