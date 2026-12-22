"""Platform neutral data model shared by all bridge components.

Both sides (Telegram and Signal) translate their native updates into the
events defined here and accept `OutgoingMessage` objects for sending. The
bridge core only ever deals with these types.

Conventions:

- text offsets and lengths (styles, mentions) are counted in UTF-16 code
  units, which is what both Telegram entities and Signal text styles use
- chat and user IDs are always strings, so that both platforms fit
- Signal messages are identified by `(author, timestamp)`; a `MessageRef`
  for Signal stores the timestamp (milliseconds, as string) in `message_id`
  and the author (account number or UUID) in `author`
"""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import Protocol, runtime_checkable

### Enums


class Platform(StrEnum):
    """The two platforms connected by the bridge."""

    TELEGRAM = "telegram"
    SIGNAL = "signal"

    @property
    def other(self) -> Platform:
        """Return the opposite platform."""
        return Platform.SIGNAL if self is Platform.TELEGRAM else Platform.TELEGRAM


class ContentType(StrEnum):
    """Content types which can be switched on or off per group pair."""

    TEXT = "text"
    MEDIA = "media"
    STICKERS = "stickers"
    REACTIONS = "reactions"
    EDITS = "edits"
    DELETIONS = "deletions"
    POLLS = "polls"
    LOCATIONS = "locations"
    CONTACTS = "contacts"


class StyleKind(StrEnum):
    """Text styles which have a mapping on at least one side."""

    BOLD = "bold"
    ITALIC = "italic"
    UNDERLINE = "underline"  # Telegram only, emulated as italic on Signal
    STRIKETHROUGH = "strikethrough"
    MONOSPACE = "monospace"  # inline code
    CODE_BLOCK = "code_block"  # Telegram "pre", monospace on Signal
    SPOILER = "spoiler"
    LINK = "link"  # text link with an explicit URL; Signal shows "text (url)"
    QUOTE = "quote"  # Telegram block quote, emulated on Signal


class AttachmentKind(StrEnum):
    """Kinds of media attachments."""

    PHOTO = "photo"
    VIDEO = "video"
    ANIMATION = "animation"  # GIF / silent looping video
    AUDIO = "audio"
    VOICE = "voice"
    VIDEO_NOTE = "video_note"
    DOCUMENT = "document"
    STICKER = "sticker"


### Value objects


@dataclass(frozen=True, slots=True)
class MessageRef:
    """Platform native reference to a single message."""

    platform: Platform
    # Telegram chat ID (e.g. "-1001234") or Signal group ID (base64)
    chat_id: str
    # Telegram message ID or Signal timestamp in milliseconds
    message_id: str
    # Signal author (number or UUID); None for Telegram
    author: str | None = None


@dataclass(frozen=True, slots=True)
class Sender:
    """The user who caused an event."""

    platform: Platform
    # Telegram user ID or Signal UUID (number if no UUID is known)
    user_id: str
    display_name: str
    # Telegram @username (without "@") or Signal phone number, if known
    username: str | None = None


@dataclass(frozen=True, slots=True)
class TextStyle:
    """A styled range of text, offsets in UTF-16 code units."""

    start: int
    length: int
    kind: StyleKind
    # Only used for StyleKind.LINK (target URL) and CODE_BLOCK (language)
    value: str | None = None


@dataclass(frozen=True, slots=True)
class Mention:
    """A mention of a user, offsets in UTF-16 code units.

    The covered text range holds a readable placeholder, e.g. "@Alice".
    """

    start: int
    length: int
    # The mentioned user on the platform where the event originated
    user: Sender


@dataclass(slots=True)
class Attachment:
    """A media file, downloaded to local disk before forwarding."""

    kind: AttachmentKind
    # Local file path; None if the file was too large to download, in which
    # case the receiving side sends a placeholder text instead
    path: Path | None
    filename: str | None = None
    content_type: str | None = None
    size: int | None = None
    # Sticker emoji, used as fallback for stickers which cannot be sent
    emoji: str | None = None
    width: int | None = None
    height: int | None = None
    duration: int | None = None  # seconds


@dataclass(frozen=True, slots=True)
class Location:
    """A shared geo location."""

    latitude: float
    longitude: float
    title: str | None = None  # venue title
    address: str | None = None  # venue address


@dataclass(frozen=True, slots=True)
class Contact:
    """A shared contact card."""

    name: str
    phone_number: str | None = None
    vcard: str | None = None


@dataclass(frozen=True, slots=True)
class Poll:
    """A poll; forwarded as an emulated text rendering."""

    question: str
    options: tuple[str, ...]
    multiple_answers: bool = False


### Events produced by the sides


def _now() -> datetime:
    """Return the current time in UTC."""
    return datetime.now(UTC)


@dataclass(slots=True, kw_only=True)
class BaseEvent:
    """Fields common to all events."""

    # Unique, stable ID used for de-duplication across restarts, e.g.
    # "telegram:update:<update_id>" or "signal:<author>:<timestamp>:<kind>"
    event_id: str
    # Telegram chat ID or Signal group ID the event belongs to
    chat_id: str
    sender: Sender
    timestamp: datetime = field(default_factory=_now)

    @property
    def platform(self) -> Platform:
        """Platform the event originated on."""
        return self.sender.platform


@dataclass(slots=True, kw_only=True)
class NewMessage(BaseEvent):
    """A new message, possibly with media, a reply or special content."""

    source: MessageRef
    # Further native messages forming this event, e.g. the other parts of
    # a Telegram album; they get mapped to the same target messages
    extra_sources: list[MessageRef] = field(default_factory=list)
    text: str = ""
    styles: list[TextStyle] = field(default_factory=list)
    mentions: list[Mention] = field(default_factory=list)
    attachments: list[Attachment] = field(default_factory=list)
    reply_to: MessageRef | None = None
    location: Location | None = None
    contact: Contact | None = None
    poll: Poll | None = None
    # Disappearing message timer in seconds (Signal), None if not set; the
    # core deletes the forwarded copies once `timestamp + expires_in` has
    # passed (best effort)
    expires_in: int | None = None
    # Text of the replied-to message, if known; used to emulate quotes
    # when the original cannot be found in the message map
    reply_preview: str | None = None


@dataclass(slots=True, kw_only=True)
class EditMessage(BaseEvent):
    """An edit of an earlier message; carries the complete new text."""

    target: MessageRef
    text: str = ""
    styles: list[TextStyle] = field(default_factory=list)
    mentions: list[Mention] = field(default_factory=list)


@dataclass(slots=True, kw_only=True)
class Reaction(BaseEvent):
    """A reaction added to (or removed from) a message."""

    target: MessageRef
    emoji: str
    remove: bool = False


@dataclass(slots=True, kw_only=True)
class DeleteMessage(BaseEvent):
    """A deletion of an earlier message.

    From Signal remote deletes, and from the `/delete` command on Telegram,
    whose Bot API does not report deletions.
    """

    target: MessageRef


@dataclass(slots=True, kw_only=True)
class ChatMigrated(BaseEvent):
    """A Telegram basic group was upgraded to a supergroup."""

    old_chat_id: str
    new_chat_id: str


type BridgeEvent = NewMessage | EditMessage | Reaction | DeleteMessage | ChatMigrated
type EventSink = Callable[[BridgeEvent], Awaitable[None]]
type ChatFilter = Callable[[str], bool]


### Outgoing messages


@dataclass(slots=True, kw_only=True)
class OutgoingMessage:
    """A message ready to be sent by a side.

    The core has already applied the sender name prefix and all content
    emulation, so a side only has to map styles, mentions and attachments
    to its native API.
    """

    text: str = ""
    styles: list[TextStyle] = field(default_factory=list)
    # Mentions which can be rendered natively on the receiving side; the
    # `user` field holds the user on the *receiving* platform
    mentions: list[Mention] = field(default_factory=list)
    attachments: list[Attachment] = field(default_factory=list)
    reply_to: MessageRef | None = None
    # Text of the replied-to message (single line, shortened), for sides
    # whose replies carry the quoted text themselves (Signal); None if
    # unknown
    quote_text: str | None = None
    # Stable key of the event this message is sent for (set by the core);
    # sides use it to resume a partially sent multi-part message on retry
    # instead of sending the parts again
    idempotency_key: str | None = None


### Health


@dataclass(frozen=True, slots=True)
class HealthStatus:
    """Health of one side."""

    platform: Platform
    ok: bool
    detail: str = ""


### Errors


class BridgeError(Exception):
    """Base class for all bridge errors."""


class TransientError(BridgeError):
    """A temporary failure; the operation should be retried with backoff.

    `retry_after` gives a server provided wait time in seconds, if known.
    """

    def __init__(self, message: str, retry_after: float | None = None) -> None:
        super().__init__(message)
        self.retry_after = retry_after


class PermanentError(BridgeError):
    """A failure which will not go away by retrying; log it and move on."""


class ConfigError(BridgeError):
    """The configuration is invalid."""


class ChatMigratedError(PermanentError):
    """The target Telegram group was upgraded to a supergroup.

    The core migrates the pair to `new_chat_id` and retries the event.
    """

    def __init__(self, message: str, new_chat_id: str) -> None:
        super().__init__(message)
        self.new_chat_id = new_chat_id


### Side interface


@runtime_checkable
class Side(Protocol):
    """Interface implemented by the Telegram and the Signal side.

    All send methods raise `TransientError` for failures worth retrying and
    `PermanentError` for everything else. They must respect the platform
    rate limits themselves (shared across all group pairs).
    """

    platform: Platform
    # Set by the core: returns True if a chat ID belongs to an enabled
    # pair. Sides must not download media for other chats (they still
    # deliver the event without attachments, so the core can log it).
    # None means "accept all" (e.g. in CLI helpers).
    chat_filter: ChatFilter | None

    async def start(self, sink: EventSink) -> None:
        """Connect and start delivering events to `sink`.

        Events must be delivered in the order received per chat. The side
        ignores messages sent by the bridge account itself.
        """
        ...

    async def stop_receiving(self) -> None:
        """Stop delivering new events to the sink; sending keeps working.

        Called first on shutdown, so that the core can drain its queues
        before calling `stop()`. Events not yet delivered to the sink stay
        unconfirmed upstream where the platform allows it.
        """
        ...

    async def stop(self) -> None:
        """Disconnect and release all resources (implies stop_receiving)."""
        ...

    def acknowledge(self, event_id: str) -> None:
        """Mark an event delivered by this side as finished.

        The core calls this exactly once per event it received, when the
        event needs no further processing: forwarded, skipped (duplicate,
        unknown chat, filtered, invalid) or failed permanently. Events
        still queued at shutdown are not acknowledged. Sides which can
        defer the upstream acknowledgement (Telegram getUpdates offsets)
        use this to make sure an event is only confirmed after it got
        forwarded; others may ignore it.
        """
        ...

    async def send_message(
        self, chat_id: str, message: OutgoingMessage
    ) -> list[MessageRef]:
        """Send a message and return refs to all created messages.

        A single outgoing message can result in several native messages,
        e.g. a Telegram album plus a separate text message.

        The ref of the message carrying the (first part of the) text or
        caption comes first, the others follow in send order. The core uses
        the first ref as target for edits, replies and reactions.
        """
        ...

    async def edit_message(self, target: MessageRef, message: OutgoingMessage) -> None:
        """Replace the text of a message sent earlier by the bridge."""
        ...

    async def delete_message(self, target: MessageRef) -> None:
        """Delete a message sent earlier by the bridge."""
        ...

    async def send_reaction(
        self,
        target: MessageRef,
        emoji: str,
        remove: bool = False,
        *,
        sender_id: str | None = None,
    ) -> bool:
        """Set or remove a reaction on behalf of `sender_id`.

        `sender_id` is the reacting user on the originating platform; sides
        which can only show a limited number of reactions per message (the
        Telegram bot sets a single one) use it to decide which reaction is
        native and to remove only the one they set for that user.

        Returns False if the emoji cannot be represented natively, so that
        the core can emulate it instead.
        """
        ...

    async def chat_available(self, chat_id: str) -> bool:
        """Check whether the bridge account can post to `chat_id`.

        Used to resume degraded pairs. Returns False if the chat is gone
        or the account is not (or no longer) a member with posting rights;
        raises `TransientError` if this cannot be determined right now.
        """
        ...

    async def health(self) -> HealthStatus:
        """Check the connection to the platform."""
        ...
