"""Telegram side of the bridge, based on python-telegram-bot (v22).

The `TelegramSide` class translates Telegram updates into the neutral
events from `model` and sends `OutgoingMessage` objects via the Bot API.

Notes:

- updates are fetched via long polling (own loop around getUpdates)
  without dropping pending updates, so messages sent while the bridge was
  down are picked up after a restart
- a batch of updates is only confirmed (offset advanced) after the core
  acknowledged all events of the batch via `acknowledge()`, so nothing is
  lost after a crash; redelivered events are de-duplicated by the core
  via their `event_id`
    - trade-off: a pair stuck in retry backoff delays the Telegram intake
      for all pairs, but no update is lost
    - an album split across two batches is forwarded as two messages,
      since a batch waits for its buffered albums to be flushed (accepted)
    - transient errors while processing a batch (sink failures, download
      errors) make the loop fetch the batch again with backoff; an update
      which fails 5 times in a row (sink, handler or album processing) is
      skipped, and a download which fails transiently 5 times in a row is
      forwarded as placeholder; health() reports these problems
    - the polling task is supervised and restarted after a crash
- all Bot API calls go through PTB's `AIORateLimiter`, which is shared
  by all group pairs
- text offsets are UTF-16 code units, which is what Telegram entities use
  natively, so styles and mentions map 1:1
- albums (messages sharing a `media_group_id`) are buffered for
  `TelegramSettings.album_delay` seconds and emitted as one `NewMessage`
- posts of linked channels and anonymous admins are attributed to the
  channel or group (its name becomes the sender name)
- media is only downloaded for chats passing `chat_filter`; files are
  stored with generated names, mode 0600, in a 0700 media dir
- reactions with custom emoji or paid reactions are ignored, since they
  have no counterpart on Signal
- the bot can only set a single reaction per message, from the standard
  `ReactionEmoji` set; `send_reaction()` returns False for anything else
  so that the core can emulate the reaction
- PTB 22 warns about time period attributes becoming `timedelta` (e.g. in
  its own `RetryAfter` handling); setting the environment variable
  `PTB_TIMEDELTA=1` opts in early and silences the warning; this module
  accepts both forms
- the Bot API does not report deleted messages, so members delete a
  message everywhere by replying to it with `/delete`: the original
  sender or a group admin with the right to delete messages may do this;
  the side emits a `DeleteMessage` for the original and deletes the
  command; the core deletes the copies on Signal, then the original on
  Telegram (best effort). The command is only handled in bridged chats
  and never forwarded; the admins of a chat are cached for a minute
"""

import asyncio
import contextlib
import datetime as dtm
import logging
import mimetypes
import re
import time
import warnings
from collections import OrderedDict
from collections.abc import Awaitable, Callable, Iterator, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from telegram import (
    Bot,
    ChatFullInfo,
    ChatMember,
    InputMediaAudio,
    InputMediaDocument,
    InputMediaPhoto,
    InputMediaVideo,
    Message,
    MessageEntity,
    MessageReactionUpdated,
    ReactionTypeEmoji,
    ReplyParameters,
    Update,
    User,
)
from telegram import Chat as TgChat
from telegram.constants import (
    ChatMemberStatus,
    FileSizeLimit,
    MediaGroupLimit,
    MessageLimit,
    ReactionEmoji,
)
from telegram.error import (
    BadRequest,
    Conflict,
    Forbidden,
    InvalidToken,
    NetworkError,
    RetryAfter,
    TelegramError,
    TimedOut,
)
from telegram.error import (
    ChatMigrated as TgChatMigrated,
)
from telegram.ext import AIORateLimiter, ExtBot
from telegram.warnings import PTBDeprecationWarning

from .config import TelegramSettings
from .formatting import utf16_len, utf16_slice
from .model import (
    Attachment,
    AttachmentKind,
    BridgeError,
    BridgeEvent,
    ChatFilter,
    ChatMigrated,
    ChatMigratedError,
    Contact,
    DeleteMessage,
    EditMessage,
    EventSink,
    HealthStatus,
    Location,
    Mention,
    MessageRef,
    NewMessage,
    OutgoingMessage,
    PermanentError,
    Platform,
    Poll,
    Reaction,
    Sender,
    StyleKind,
    TextStyle,
    TransientError,
)

log = logging.getLogger(__name__)

### Constants

# Update types the bridge needs; must be requested explicitly, since
# message_reaction updates are not sent by default
ALLOWED_UPDATES: list[str] = [
    Update.MESSAGE,
    Update.EDITED_MESSAGE,
    Update.MESSAGE_REACTION,
    Update.MY_CHAT_MEMBER,
]

# Long polling timeout and backoff after polling errors, in seconds
POLL_TIMEOUT = 30
POLL_BACKOFF_MIN = 1.0
POLL_BACKOFF_MAX = 60.0
# Delay before restarting a crashed polling loop, in seconds
POLL_RESTART_DELAY = 5.0

# The Bot API refuses to hand out files larger than this to bots
BOT_API_DOWNLOAD_LIMIT: int = int(FileSizeLimit.FILESIZE_DOWNLOAD)

MAX_TEXT_LENGTH: int = int(MessageLimit.MAX_TEXT_LENGTH)
MAX_CAPTION_LENGTH: int = int(MessageLimit.CAPTION_LENGTH)
MAX_MEDIA_GROUP_SIZE: int = int(MediaGroupLimit.MAX_MEDIA_LENGTH)

# Reactions a bot may set, with emoji variation selectors removed for
# matching (e.g. Signal sends "❤️" while Telegram uses "❤")
_VARIATION_SELECTOR = "\ufe0f"
ALLOWED_REACTIONS: dict[str, str] = {
    str(emoji).replace(_VARIATION_SELECTOR, ""): str(emoji) for emoji in ReactionEmoji
}

# Number of partially sent messages to remember, see `send_message()`
_SEND_PROGRESS_MEMORY = 1000

# Consecutive failures after which an update is skipped
MAX_SINK_FAILURES = 5

# Consecutive transient failures after which a download is given up
MAX_DOWNLOAD_FAILURES = 5

# Number of users to remember for resolving @username mentions
_USER_MEMORY = 10_000

# Number of bot reactions to remember, see `TelegramSide._bot_reactions`
_REACTION_MEMORY = 10_000

STYLE_TO_ENTITY: dict[StyleKind, str] = {
    StyleKind.BOLD: MessageEntity.BOLD,
    StyleKind.ITALIC: MessageEntity.ITALIC,
    StyleKind.UNDERLINE: MessageEntity.UNDERLINE,
    StyleKind.STRIKETHROUGH: MessageEntity.STRIKETHROUGH,
    StyleKind.MONOSPACE: MessageEntity.CODE,
    StyleKind.CODE_BLOCK: MessageEntity.PRE,
    StyleKind.SPOILER: MessageEntity.SPOILER,
    StyleKind.LINK: MessageEntity.TEXT_LINK,
    StyleKind.QUOTE: MessageEntity.BLOCKQUOTE,
}

ENTITY_TO_STYLE: dict[str, StyleKind] = {
    entity: kind for kind, entity in STYLE_TO_ENTITY.items()
} | {MessageEntity.EXPANDABLE_BLOCKQUOTE: StyleKind.QUOTE}

# Attachment kinds which can be sent together in one media group; Telegram
# allows mixing photos and videos, but documents and audio files can only
# be grouped with their own kind
_MEDIA_GROUP_KEYS: dict[AttachmentKind, str] = {
    AttachmentKind.PHOTO: "visual",
    AttachmentKind.VIDEO: "visual",
    AttachmentKind.DOCUMENT: "document",
    AttachmentKind.AUDIO: "audio",
}

# Attachment kinds which cannot carry a caption
_NO_CAPTION_KINDS = frozenset({AttachmentKind.STICKER, AttachmentKind.VIDEO_NOTE})

# File suffixes Telegram accepts for stickers
_STICKER_SUFFIXES = frozenset({".webp", ".tgs", ".webm"})

# Prefix of PermanentError messages for chat level problems
CHAT_UNAVAILABLE = "chat unavailable: "

# BadRequest messages (lower case parts) which mean that the chat itself
# cannot be used by the bot
_CHAT_PROBLEMS = (
    "chat not found",
    "bot was kicked",
    "bot is not a member",
    "have no rights to send a message",
    "not enough rights to send text messages",
)

# BadRequest message (lower case part) for content specific rights, e.g.
# "not enough rights to send photos to the chat"
_MEDIA_RIGHTS_PROBLEM = "not enough rights to send"

# Placeholder for media the chat does not allow
MEDIA_NOT_ALLOWED = "[media not allowed in this chat: {name}]"

# Maximum length of original file names kept as metadata, in UTF-8 bytes
MAX_FILENAME_BYTES = 255

_SAFE_SUFFIX = re.compile(r"^\.[A-Za-z0-9]{1,10}$")

# Seconds for which the admins of a chat are cached for `/delete`
ADMIN_CACHE_SECONDS = 60.0

# Command deleting the replied-to message on both sides, optionally
# addressed to a bot (`/delete@name`) and followed by ignored text
_DELETE_COMMAND = re.compile(r"/delete(?:@(\w+))?(?:\s|$)", re.IGNORECASE)


### Helpers


def _boundary_slice(text: str, start: int, end: int) -> tuple[str, int]:
    """Return the UTF-16 slice start..end, moving `end` back by one unit if
    it would split a surrogate pair; `start` must be a code point boundary.
    """
    try:
        return utf16_slice(text, start, end), end
    except ValueError:
        return utf16_slice(text, start, end - 1), end - 1


def split_text(
    text: str, entities: Sequence[MessageEntity], limit: int = MAX_TEXT_LENGTH
) -> list[tuple[str, list[MessageEntity]]]:
    """Split `text` into chunks of at most `limit` UTF-16 code units.

    Chunks are cut after the last newline or space within the limit, if
    possible (but not in the first half of a chunk), and never inside a
    surrogate pair. Whitespace-only chunks are dropped. Entities are
    clipped to and shifted into their chunks.
    """
    if limit < 2:
        raise ValueError(f"limit must be at least 2, got {limit}")
    total = utf16_len(text)
    if total <= limit:
        return [(text, list(entities))]
    chunks: list[tuple[str, list[MessageEntity]]] = []
    start = 0
    while start < total:
        chunk, end = _boundary_slice(text, start, min(start + limit, total))
        if end < total:
            cut = max(chunk.rfind("\n"), chunk.rfind(" "))
            # Only cut at whitespace in the second half, to avoid tiny chunks
            if cut >= len(chunk) // 2:
                chunk = chunk[: cut + 1]
                end = start + utf16_len(chunk)
        if chunk.strip():
            chunks.append((chunk, _clip_entities(entities, start, end)))
        start = end
    return chunks


def _clip_entities(
    entities: Sequence[MessageEntity], start: int, end: int
) -> list[MessageEntity]:
    """Return the parts of `entities` within [start, end), shifted to 0."""
    clipped = []
    for entity in entities:
        first = max(entity.offset, start)
        last = min(entity.offset + entity.length, end)
        if last <= first:
            continue
        clipped.append(
            MessageEntity(
                type=entity.type,
                offset=first - start,
                length=last - first,
                url=entity.url,
                user=entity.user,
                language=entity.language,
                custom_emoji_id=entity.custom_emoji_id,
            )
        )
    return clipped


def styles_to_entities(
    styles: Sequence[TextStyle], mentions: Sequence[Mention] = ()
) -> list[MessageEntity]:
    """Map neutral styles and mentions to Telegram message entities.

    Mentions become `text_mention` entities, which work for all users,
    including those without a username. Mentions of non-Telegram users
    and links without a URL are skipped.
    """
    entities = []
    for style in styles:
        if style.length <= 0:
            continue
        entity_type = STYLE_TO_ENTITY[style.kind]
        url = None
        language = None
        if style.kind is StyleKind.LINK:
            if not style.value:
                log.debug("Skipping link style without URL: %r", style)
                continue
            url = style.value
        elif style.kind is StyleKind.CODE_BLOCK:
            language = style.value or None
        entities.append(
            MessageEntity(
                type=entity_type,
                offset=style.start,
                length=style.length,
                url=url,
                language=language,
            )
        )
    for mention in mentions:
        user = mention.user
        if (
            user.platform is not Platform.TELEGRAM
            or not user.user_id.lstrip("-").isdigit()
        ):
            log.warning("Cannot render mention of a %s user on Telegram", user.platform)
            continue
        entities.append(
            MessageEntity(
                type=MessageEntity.TEXT_MENTION,
                offset=mention.start,
                length=mention.length,
                user=User(
                    id=int(user.user_id),
                    first_name=user.display_name,
                    is_bot=False,
                    username=user.username,
                ),
            )
        )
    entities.sort(key=lambda entity: (entity.offset, -entity.length))
    return entities


def normalize_reaction(emoji: str) -> str | None:
    """Return the Telegram form of `emoji` if a bot may use it, else None."""
    return ALLOWED_REACTIONS.get(emoji.replace(_VARIATION_SELECTOR, ""))


def _seconds(value: int | float | dtm.timedelta | None) -> float | None:
    """Convert a PTB time period (int seconds or timedelta) to seconds."""
    if value is None:
        return None
    if isinstance(value, dtm.timedelta):
        return value.total_seconds()
    return float(value)


def _time_attr(obj: object, name: str) -> float | None:
    """Read a PTB time period attribute without deprecation warnings.

    PTB 22 is moving these attributes from int to timedelta and warns when
    they are accessed in the old mode; both forms are accepted here.
    """
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", PTBDeprecationWarning)
        return _seconds(getattr(obj, name))


@contextlib.contextmanager
def _api_errors(action: str) -> Iterator[None]:
    """Translate python-telegram-bot errors into bridge errors.

    Network problems, timeouts, HTTP 5xx (all `NetworkError`) and rate
    limits are transient. Everything else cannot be fixed by retrying.
    Problems with the chat itself (bot removed, chat gone or migrated,
    missing rights) get the `CHAT_UNAVAILABLE` prefix, so that the core
    can report them as pair level problems.
    """
    try:
        yield
    except RetryAfter as exc:
        raise TransientError(
            f"{action}: rate limited", retry_after=_time_attr(exc, "retry_after")
        ) from exc
    except TgChatMigrated as exc:
        raise ChatMigratedError(
            f"{action}: chat migrated to {exc.new_chat_id}",
            new_chat_id=str(exc.new_chat_id),
        ) from exc
    except Forbidden as exc:
        raise PermanentError(f"{CHAT_UNAVAILABLE}{action}: {exc.message}") from exc
    except BadRequest as exc:
        # Must come before NetworkError, since BadRequest derives from it
        lower = exc.message.lower()
        if any(problem in lower for problem in _CHAT_PROBLEMS):
            raise PermanentError(f"{CHAT_UNAVAILABLE}{action}: {exc.message}") from exc
        if _MEDIA_RIGHTS_PROBLEM in lower:
            raise _MediaNotAllowedError(f"{action}: {exc.message}") from exc
        raise PermanentError(f"{action}: {exc.message}") from exc
    except InvalidToken:
        # PTB's message can contain the token; never pass it on or chain it
        raise PermanentError("Telegram rejected the bot token") from None
    except Conflict as exc:
        raise PermanentError(f"{action}: {exc.message}") from exc
    except (TimedOut, NetworkError) as exc:
        raise TransientError(f"{action}: {exc.message}") from exc
    except TelegramError as exc:
        # e.g. EndPointNotFound or unparsable (non-JSON) server replies
        raise TransientError(f"{action}: {exc.message}") from exc


def _chat_int(chat_id: str) -> int:
    """Convert a neutral chat ID into a Telegram chat ID."""
    try:
        return int(chat_id)
    except ValueError as exc:
        raise PermanentError(f"invalid Telegram chat ID: {chat_id!r}") from exc


def _message_int(ref: MessageRef) -> int:
    """Return the Telegram message ID of `ref`."""
    if ref.platform is not Platform.TELEGRAM:
        raise PermanentError(f"not a Telegram message: {ref!r}")
    try:
        return int(ref.message_id)
    except ValueError as exc:
        raise PermanentError(f"invalid Telegram message ID: {ref!r}") from exc


def _ref(message: Message) -> MessageRef:
    """Return a neutral reference to a Telegram message."""
    return MessageRef(
        platform=Platform.TELEGRAM,
        chat_id=str(message.chat_id),
        message_id=str(message.message_id),
    )


def _user_sender(user: User) -> Sender:
    """Return a neutral sender for a Telegram user."""
    return Sender(
        platform=Platform.TELEGRAM,
        user_id=str(user.id),
        display_name=user.full_name,
        username=user.username,
    )


def _chat_sender(chat: TgChat) -> Sender:
    """Return a neutral sender for a chat posting on its own behalf.

    This is used for anonymous group admins and linked channels.
    """
    return Sender(
        platform=Platform.TELEGRAM,
        user_id=str(chat.id),
        display_name=chat.effective_name or str(chat.id),
        username=chat.username,
    )


def _remove_file(path: Path | None) -> None:
    """Remove a (partially) downloaded file, if there is one."""
    if path is not None:
        path.unlink(missing_ok=True)


def _cap_filename(name: str, limit: int = MAX_FILENAME_BYTES) -> str:
    """Cap `name` at `limit` UTF-8 bytes, cutting on a code point boundary."""
    return name.encode("utf-8")[:limit].decode("utf-8", "ignore")


def _safe_suffix(*names: str | None) -> str:
    """Return the first safe file name suffix found in `names`."""
    for name in names:
        if not name:
            continue
        suffix = Path(name).suffix
        if _SAFE_SUFFIX.match(suffix):
            return suffix.lower()
    return ""


def _chat_info(chat: TgChat) -> dict[str, Any]:
    """Return a short description of a chat for the helper CLI."""
    return {
        "id": chat.id,
        "title": chat.effective_name,
        "type": chat.type,
        "username": chat.username,
    }


### Media extraction


@dataclass(slots=True)
class _MediaSpec:
    """A downloadable file found in a message."""

    kind: AttachmentKind
    file_id: str
    file_unique_id: str
    size: int | None = None
    filename: str | None = None
    content_type: str | None = None
    emoji: str | None = None
    width: int | None = None
    height: int | None = None
    duration: float | None = None


def _media_spec(message: Message) -> _MediaSpec | None:
    """Return the media file contained in `message`, if any."""
    if message.photo:
        photo = max(message.photo, key=lambda size: size.width * size.height)
        return _MediaSpec(
            kind=AttachmentKind.PHOTO,
            file_id=photo.file_id,
            file_unique_id=photo.file_unique_id,
            size=photo.file_size,
            content_type="image/jpeg",
            width=photo.width,
            height=photo.height,
        )
    if message.sticker:
        return _sticker_spec(message)
    # Animations also set message.document for backward compatibility, so
    # they have to be checked first
    simple_media: list[tuple[AttachmentKind, Any]] = [
        (AttachmentKind.ANIMATION, message.animation),
        (AttachmentKind.VIDEO, message.video),
        (AttachmentKind.VIDEO_NOTE, message.video_note),
        (AttachmentKind.AUDIO, message.audio),
        (AttachmentKind.VOICE, message.voice),
        (AttachmentKind.DOCUMENT, message.document),
    ]
    for kind, media in simple_media:
        if media is None:
            continue
        width = getattr(media, "width", None)
        height = getattr(media, "height", None)
        if kind is AttachmentKind.VIDEO_NOTE:
            width = height = media.length
        return _MediaSpec(
            kind=kind,
            file_id=media.file_id,
            file_unique_id=media.file_unique_id,
            size=media.file_size,
            filename=getattr(media, "file_name", None),
            content_type=getattr(media, "mime_type", None)
            or ("video/mp4" if kind is AttachmentKind.VIDEO_NOTE else None),
            width=width,
            height=height,
            duration=(
                _time_attr(media, "duration")
                if kind is not AttachmentKind.DOCUMENT
                else None
            ),
        )
    return None


def _sticker_spec(message: Message) -> _MediaSpec:
    """Return the media spec for a sticker.

    Static stickers (WebP) are downloaded as is. Animated (TGS) and video
    (WebM) stickers cannot be shown as images elsewhere, so their static
    thumbnail is used instead, if there is one. Otherwise the sticker file
    itself is downloaded with its animated content type, which the core
    replaces with the sticker emoji.
    """
    sticker = message.sticker
    thumb = sticker.thumbnail
    if (sticker.is_animated or sticker.is_video) and thumb is not None:
        return _MediaSpec(
            kind=AttachmentKind.STICKER,
            file_id=thumb.file_id,
            file_unique_id=thumb.file_unique_id,
            size=thumb.file_size,
            emoji=sticker.emoji,
            width=thumb.width,
            height=thumb.height,
        )
    if sticker.is_animated:
        filename, content_type = "sticker.tgs", "application/x-tgsticker"
    elif sticker.is_video:
        filename, content_type = "sticker.webm", "video/webm"
    else:
        filename, content_type = "sticker.webp", "image/webp"
    return _MediaSpec(
        kind=AttachmentKind.STICKER,
        file_id=sticker.file_id,
        file_unique_id=sticker.file_unique_id,
        size=sticker.file_size,
        filename=filename,
        content_type=content_type,
        emoji=sticker.emoji,
        width=sticker.width,
        height=sticker.height,
    )


def _preview(message: Message) -> str:
    """Return a short text describing `message`, used for reply quotes."""
    text = message.text or message.caption
    if text:
        return text
    spec = _media_spec(message)
    if spec is not None:
        return f"[{spec.kind.value.replace('_', ' ')}]"
    if message.poll:
        return f"[poll: {message.poll.question}]"
    if message.location or message.venue:
        return "[location]"
    if message.contact:
        return "[contact]"
    return "[message]"


@dataclass(slots=True)
class _SendStep:
    """One Bot API call of a (possibly multi-part) outgoing message."""

    # Sends the part with the given entities and returns the messages
    func: Callable[[list[MessageEntity]], Awaitable[list[Message]]]
    entities: list[MessageEntity]
    # True for the part carrying the caption or (first part of the) text
    primary: bool = False

    async def send(self) -> list[Message]:
        """Send the part, falling back to plain text on entity errors."""
        return await _entity_fallback(self.func, self.entities)


class _MediaNotAllowedError(PermanentError):
    """The chat does not allow the bot to send this kind of media."""


class _BatchFailure(Exception):
    """Processing updates failed; the cause is available as `__cause__`."""

    def __init__(self, message: str, update_ids: Sequence[int]) -> None:
        super().__init__(message)
        # Updates which could not be processed
        self.update_ids = tuple(update_ids)


class _SinkError(_BatchFailure):
    """The event sink raised an exception."""


### Album buffer


@dataclass(slots=True)
class _Album:
    """Messages of one media group, collected until the group is complete."""

    update_id: int
    messages: list[Message] = field(default_factory=list)
    timer: asyncio.Task | None = None
    # IDs of all updates forming the album, in arrival order
    update_ids: list[int] = field(default_factory=list)


### Side implementation


class TelegramSide:
    """`Side` implementation for Telegram, using a bot account."""

    platform: Platform = Platform.TELEGRAM
    # Set by the core: True if a chat ID belongs to an enabled pair; media
    # of other chats is never downloaded; None accepts all chats
    chat_filter: ChatFilter | None = None

    # Bot token
    token: str = ""
    # Telegram specific settings
    settings: TelegramSettings | None = None
    # Directory for downloaded media files
    media_dir: Path | None = None
    # Largest file to download in bytes; capped at the Bot API limit
    max_download_size: int = BOT_API_DOWNLOAD_LIMIT
    # PTB bot used for all API calls; set in the constructor
    bot: Bot | None = None
    # Receiver for the events
    _sink: EventSink | None = None
    # True while the side is started
    _running: bool = False
    # Polling task; set by start()
    _poll_task: asyncio.Task | None = None
    # Pending albums by (chat_id, media_group_id); set in the constructor
    _albums: dict[tuple[int, str], _Album] | None = None
    # Serializes event handling and album flushes, so that events are
    # delivered in order; set in the constructor
    _lock: asyncio.Lock | None = None
    # IDs of emitted events which the core has not acknowledged yet; set
    # in the constructor
    _unacked: set[str] | None = None
    # Set whenever an event got acknowledged or an album was flushed; set
    # in the constructor
    _progress: asyncio.Event | None = None
    # Sink failure of a delayed album flush, raised by _wait_for_batch so
    # that the batch gets redelivered
    _batch_error: _BatchFailure | TransientError | None = None
    # Problem processing updates (handler, sink or album failures), shown
    # by health() until the next batch is confirmed
    _processing_problem: str | None = None
    # Set while media downloads fail transiently, shown by health() until
    # the next batch is confirmed
    _media_problem: str | None = None
    # Consecutive transient download failures per file_unique_id; set in
    # the constructor
    _download_failures: dict[str, int] | None = None
    # Consecutive sink failures per update ID; set in the constructor
    _sink_failures: dict[int, int] | None = None
    # Updates skipped after repeated sink failures (poison events); set in
    # the constructor
    _skipped_updates: set[int] | None = None
    # Polling problem reported by health() until the next successful poll,
    # e.g. a Conflict with another instance or a crashed polling task
    _poll_problem: str | None = None
    # Known users by lower case username, used to resolve @mentions;
    # set in the constructor
    _users: OrderedDict[str, Sender] | None = None
    # Last reaction the bot set per (chat_id, message_id), most recent
    # last; set in the constructor
    _bot_reactions: OrderedDict[tuple[int, int], tuple[str, str | None]] | None = None
    # Admins allowed to delete messages per chat, with the expiry time
    # (monotonic); set in the constructor
    _admin_cache: dict[int, tuple[float, frozenset[int]]] | None = None
    # Consecutive transient failures of the `/delete` rights check per
    # update ID; set in the constructor
    _rights_failures: dict[int, int] | None = None
    # Messages delivered so far per step, by idempotency key, for sends
    # which failed part-way; oldest first; set in the constructor
    _send_progress: OrderedDict[str, list[list[Message]]] | None = None

    def __init__(
        self,
        token: str,
        settings: TelegramSettings,
        media_dir: Path,
        *,
        max_download_size: int,
        bot: Bot | None = None,
    ) -> None:
        """Create the side.

        Args:
            token: Bot API token; ignored if `bot` is given.
            settings: Telegram settings from the config.
            media_dir: Directory to download media files to.
            max_download_size: Largest file to download, in bytes; larger
                files are forwarded as placeholders. Values above the Bot
                API download limit (20 MB) are capped.
            bot: Pre-configured bot instance (used by the tests); without
                it, an `ExtBot` with an `AIORateLimiter` is created.
        """
        if bot is None and not token:
            raise ValueError("a bot token is required")
        if max_download_size < 0:
            raise ValueError(f"invalid max_download_size: {max_download_size}")
        self.token = token
        self.settings = settings
        self.media_dir = Path(media_dir)
        self.max_download_size = min(max_download_size, BOT_API_DOWNLOAD_LIMIT)
        self._albums = {}
        self._lock = asyncio.Lock()
        self._unacked = set()
        self._progress = asyncio.Event()
        self._users = OrderedDict()
        self._sink_failures = {}
        self._download_failures = {}
        self._skipped_updates = set()
        self._bot_reactions = OrderedDict()
        self._send_progress = OrderedDict()
        self._admin_cache = {}
        self._rights_failures = {}
        if bot is None:
            bot = ExtBot(token, rate_limiter=AIORateLimiter())
        self.bot = bot

    ### Lifecycle

    async def start(self, sink: EventSink) -> None:
        """Start polling and deliver events to `sink`.

        Works inside an already running event loop. Pending updates are
        not dropped, so updates received while the bridge was down are
        delivered as well.
        """
        if self._running:
            raise RuntimeError("Telegram side is already running")
        self._sink = sink
        self.media_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.media_dir.chmod(0o700)
        with _api_errors("start"):
            await self.bot.initialize()
            # Polling does not work while a webhook is set; keep its updates
            await self.bot.delete_webhook(drop_pending_updates=False)
        log.info("Telegram bot @%s connected", self.bot.username)
        self._running = True
        self._start_polling()

    def _start_polling(self) -> None:
        """Start the (supervised) polling task."""
        self._poll_task = asyncio.create_task(self._poll_loop(), name="tg-polling")
        self._poll_task.add_done_callback(self._poll_task_done)

    async def stop_receiving(self) -> None:
        """Stop polling; sending keeps working until `stop()`.

        The getUpdates offset is not advanced for the current batch, so
        updates whose events were not acknowledged yet are delivered again
        after a restart. Buffered album parts are dropped for the same
        reason.
        """
        task, self._poll_task = self._poll_task, None
        if task is not None:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        async with self._lock:
            for album in self._albums.values():
                if album.timer is not None:
                    album.timer.cancel()
            self._albums.clear()
        self._unacked.clear()
        self._batch_error = None
        if task is not None:
            log.info("Telegram polling stopped")

    async def stop(self) -> None:
        """Stop polling and release all resources (see `stop_receiving`)."""
        if not self._running:
            return
        await self.stop_receiving()
        self._running = False
        await self.bot.shutdown()
        log.info("Telegram side stopped")

    def acknowledge(self, event_id: str) -> None:
        """Mark an emitted event as finished (called by the core).

        Unknown or repeated IDs (e.g. redelivered duplicates or events from
        before a restart) are ignored.
        """
        if event_id not in self._unacked:
            log.debug("Ignoring acknowledgement of untracked event %s", event_id)
            return
        self._unacked.remove(event_id)
        self._progress.set()

    async def health(self) -> HealthStatus:
        """Check that the Bot API is reachable and polling is running."""
        problem = self._poll_problem or self._processing_problem or self._media_problem
        if self._running and problem is not None:
            return HealthStatus(platform=self.platform, ok=False, detail=problem)
        try:
            with _api_errors("health check"):
                async with self._session():
                    me = await self.bot.get_me()
        except (TransientError, PermanentError) as exc:
            return HealthStatus(platform=self.platform, ok=False, detail=str(exc))
        return HealthStatus(platform=self.platform, ok=True, detail=f"@{me.username}")

    @contextlib.asynccontextmanager
    async def _session(self) -> Any:
        """Make sure the bot is initialized, also when not running."""
        if self._running:
            yield
            return
        await self.bot.initialize()
        try:
            yield
        finally:
            await self.bot.shutdown()

    ### Polling

    async def _poll_loop(self) -> None:
        """Fetch update batches; confirm a batch only after it got forwarded.

        Telegram confirms updates cumulatively via the offset of the next
        getUpdates call. The next batch is therefore only requested after
        all events of the current batch were acknowledged by the core and
        all buffered albums were flushed (and acknowledged).
        """
        offset: int | None = None
        backoff = POLL_BACKOFF_MIN
        sink_backoff = POLL_BACKOFF_MIN
        while True:
            try:
                with _api_errors("poll updates"):
                    try:
                        updates = await self.bot.get_updates(
                            offset=offset,
                            timeout=POLL_TIMEOUT,
                            allowed_updates=ALLOWED_UPDATES,
                        )
                    except Conflict:
                        self._poll_problem = "another instance is polling"
                        raise
            except TransientError as exc:
                delay = exc.retry_after or backoff
                log.warning(
                    "Telegram polling failed (%s), retrying in %.0fs", exc, delay
                )
                await asyncio.sleep(delay)
                backoff = min(backoff * 2, POLL_BACKOFF_MAX)
                continue
            except PermanentError as exc:
                # e.g. another instance is polling (Conflict); keep trying,
                # but slowly, since this needs operator attention
                log.error("Telegram polling failed: %s", exc)
                if self._poll_problem is None:
                    self._poll_problem = f"polling failed: {exc}"
                await asyncio.sleep(POLL_BACKOFF_MAX)
                continue
            backoff = POLL_BACKOFF_MIN
            self._poll_problem = None
            if not updates:
                continue
            try:
                for update in updates:
                    await self._handle_batch_update(update)
                await self._wait_for_batch()
            except (_BatchFailure, TransientError) as exc:
                # Re-fetch the same (unconfirmed) batch; the core's store
                # de-duplicates the events which already got through
                if isinstance(exc, _BatchFailure):
                    self._processing_problem = "processing updates failing"
                    self._count_failure(exc)
                    log.error(
                        "%s, retrying in %.0fs",
                        exc,
                        sink_backoff,
                        exc_info=exc.__cause__,
                    )
                else:
                    log.warning(
                        "Failed to process Telegram updates (%s), retrying in %.0fs",
                        exc,
                        sink_backoff,
                    )
                await self._reset_batch()
                await asyncio.sleep(sink_backoff)
                sink_backoff = min(sink_backoff * 2, POLL_BACKOFF_MAX)
                continue
            sink_backoff = POLL_BACKOFF_MIN
            offset = updates[-1].update_id + 1
            self._sink_failures.clear()
            self._skipped_updates.clear()
            self._download_failures.clear()
            self._processing_problem = None
            self._media_problem = None
            log.debug("Telegram updates confirmed up to %d", offset - 1)

    async def _handle_batch_update(self, update: Update) -> None:
        """Handle one update of a batch; failures are retried with the batch.

        Unexpected exceptions (bugs, malformed updates) are wrapped, so that
        they are counted per update like sink failures and the update gets
        skipped eventually instead of stalling the intake.
        """
        if update.update_id in self._skipped_updates:
            log.debug("Skipping update %d", update.update_id)
            return
        try:
            await self.handle_update(update)
        except _BatchFailure, TransientError:
            raise
        except Exception as exc:
            raise _BatchFailure(
                f"Failed to handle Telegram update {update.update_id}",
                [update.update_id],
            ) from exc

    def _count_failure(self, exc: _BatchFailure) -> None:
        """Count a failure per update; skip updates which keep failing."""
        for update_id in exc.update_ids:
            failures = self._sink_failures.get(update_id, 0) + 1
            self._sink_failures[update_id] = failures
            if failures >= MAX_SINK_FAILURES:
                log.error("Skipping update %d after repeated failures", update_id)
                self._skipped_updates.add(update_id)

    async def _wait_for_batch(self) -> None:
        """Wait until all emitted events are acknowledged, albums included.

        Raises the error of a failed delayed album flush.
        """
        while True:
            if self._batch_error is not None:
                raise self._batch_error
            if not (self._unacked or self._albums):
                return
            self._progress.clear()
            await self._progress.wait()

    async def _reset_batch(self) -> None:
        """Forget all state of a failed batch before it is fetched again."""
        async with self._lock:
            for album in self._albums.values():
                if album.timer is not None:
                    album.timer.cancel()
            self._albums.clear()
        self._unacked.clear()
        self._batch_error = None

    def _poll_task_done(self, task: asyncio.Task) -> None:
        """Supervise the polling task: log a crash and restart polling."""
        if task.cancelled() or task is not self._poll_task:
            return
        exc = task.exception()
        if exc is None:
            return
        # Unconfirmed updates are delivered again after the restart
        self._poll_problem = f"polling crashed: {type(exc).__name__}"
        log.error(
            "Telegram polling crashed, restarting in %.0fs",
            POLL_RESTART_DELAY,
            exc_info=exc,
        )
        self._poll_task = asyncio.create_task(
            self._restart_polling(), name="tg-polling-restart"
        )

    async def _restart_polling(self) -> None:
        """Restart the polling loop after a crash."""
        await asyncio.sleep(POLL_RESTART_DELAY)
        await self._reset_batch()
        if self._running and self._poll_task is asyncio.current_task():
            self._start_polling()

    ### Receiving

    async def handle_update(self, update: Update) -> None:
        """Translate one update into events and deliver them in order."""
        async with self._lock:
            if update.message is not None:
                await self._handle_message(update.update_id, update.message)
            elif update.edited_message is not None:
                await self._handle_edit(update.update_id, update.edited_message)
            elif update.message_reaction is not None:
                await self._handle_reaction(update.update_id, update.message_reaction)
            elif update.my_chat_member is not None:
                member = update.my_chat_member
                log.info(
                    "Bot membership in chat %s (%s) changed: %s -> %s",
                    member.chat.id,
                    member.chat.effective_name,
                    member.old_chat_member.status,
                    member.new_chat_member.status,
                )
            else:
                log.debug("Ignoring Telegram update %s", update.update_id)

    async def _emit(
        self, event: BridgeEvent, update_ids: Sequence[int] | None = None
    ) -> None:
        """Deliver one event to the sink.

        `update_ids` are the updates forming the event; by default, the
        update ID in the event ID.
        """
        if self._sink is None:
            raise RuntimeError("Telegram side has not been started")
        log.debug("Telegram event %s (%s)", event.event_id, type(event).__name__)
        self._unacked.add(event.event_id)
        # The core's sink only enqueues, so failures are unexpected; since
        # the sink is foreign code, any exception is wrapped, so that the
        # polling loop can retry the batch instead of dying (see _poll_loop)
        try:
            await self._sink(event)
        except Exception as exc:
            if update_ids is None:
                update_ids = [int(event.event_id.split(":")[2])]
            raise _SinkError(
                f"Failed to deliver Telegram event {event.event_id}", update_ids
            ) from exc

    def _remember_user(self, user: User | None, chat_id: int) -> None:
        """Remember a user, so that @username mentions can be resolved.

        Only users of bridged chats are remembered (bounded LRU cache).
        """
        if user is None or user.is_bot or not user.username:
            return
        if self.chat_filter is not None and not self.chat_filter(str(chat_id)):
            return
        key = user.username.lower()
        self._users[key] = _user_sender(user)
        self._users.move_to_end(key)
        while len(self._users) > _USER_MEMORY:
            self._users.popitem(last=False)

    def _sender(self, message: Message) -> Sender | None:
        """Return the sender of `message`, or None to ignore it.

        Messages from bots (including the bridge itself) are ignored;
        messages posted on behalf of a chat (anonymous admins, linked
        channels) are attributed to that chat.
        """
        if message.sender_chat is not None:
            return _chat_sender(message.sender_chat)
        user = message.from_user
        if user is None or user.is_bot:
            return None
        self._remember_user(user, message.chat_id)
        return _user_sender(user)

    async def _handle_message(self, update_id: int, message: Message) -> None:
        """Handle a new message, buffering album parts."""
        chat_id = message.chat_id
        if message.migrate_to_chat_id is not None:
            await self._flush_chat_albums(chat_id)
            user = message.from_user
            await self._emit(
                ChatMigrated(
                    event_id=f"telegram:update:{update_id}",
                    chat_id=str(chat_id),
                    sender=(
                        _user_sender(user)
                        if user is not None
                        else _chat_sender(message.chat)
                    ),
                    timestamp=message.date,
                    old_chat_id=str(chat_id),
                    new_chat_id=str(message.migrate_to_chat_id),
                )
            )
            return
        if message.migrate_from_chat_id is not None:
            log.debug("Ignoring migration notice in chat %s", chat_id)
            return
        if self._sender(message) is None:
            log.debug("Ignoring message %s from a bot", message.message_id)
            return
        if self._is_delete_command(message):
            await self._flush_chat_albums(chat_id)
            await self._handle_delete_command(update_id, message)
            return
        if message.media_group_id is not None:
            self._add_to_album(update_id, message)
            return
        await self._flush_chat_albums(chat_id)
        event = await self._build_new_message(update_id, [message])
        if event is None:
            log.debug(
                "Ignoring message %s in chat %s without bridgeable content",
                message.message_id,
                chat_id,
            )
            return
        await self._emit(event)

    def _is_delete_command(self, message: Message) -> bool:
        """Return True if `message` is a `/delete` command for this bot.

        Commands addressed to another bot (`/delete@other_bot`) and
        forwarded messages are normal messages.
        """
        if message.text is None or message.forward_origin is not None:
            return False
        match = _DELETE_COMMAND.match(message.text)
        if match is None:
            return False
        name = match[1]
        return name is None or name.lower() == (self.bot.username or "").lower()

    async def _handle_delete_command(self, update_id: int, message: Message) -> None:
        """Delete the replied-to message on both sides, if allowed.

        The command is never forwarded. It is only handled in bridged
        chats, so that nobody can use the bot to delete messages in other
        groups. Refused commands stay visible, so the sender sees that
        nothing happened. For allowed commands, the side emits a
        `DeleteMessage` and deletes the command; the core deletes the
        copies on Signal first and then the target on Telegram, so that
        a failure on Signal leaves the target in place for another try.
        """
        chat_id = message.chat_id
        if self.chat_filter is not None and not self.chat_filter(str(chat_id)):
            log.debug("Ignoring /delete in chat %s without enabled pair", chat_id)
            return
        target = message.reply_to_message
        if target is None or target.forum_topic_created is not None:
            log.info(
                "Ignoring /delete without a replied-to message in chat %s", chat_id
            )
            return
        author = target.from_user
        if target.sender_chat is None and (author is None or author.is_bot):
            # Messages of the bridge come from Signal and cannot be deleted
            # there; other bots' messages are never forwarded
            log.info(
                "Refusing /delete of bot message %s in chat %s",
                target.message_id,
                chat_id,
            )
            return
        if target.is_automatic_forward:
            # Comments in a channel's discussion group implicitly reply to
            # the forwarded channel post; deleting it would detach them
            log.info(
                "Refusing /delete of channel post %s in chat %s",
                target.message_id,
                chat_id,
            )
            return
        try:
            allowed = await self._may_delete(message, target)
        except TransientError:
            failures = self._rights_failures.get(update_id, 0) + 1
            if failures < MAX_SINK_FAILURES:
                self._rights_failures[update_id] = failures
                raise
            self._rights_failures.pop(update_id, None)
            log.warning(
                "Cannot check the rights for /delete in chat %s, giving up", chat_id
            )
            allowed = False
        except PermanentError as exc:
            log.warning(
                "Cannot check the rights for /delete in chat %s: %s", chat_id, exc
            )
            allowed = False
        self._rights_failures.pop(update_id, None)
        if not allowed:
            log.info(
                "Refusing /delete of message %s in chat %s: not the sender or"
                " an admin with the right to delete messages",
                target.message_id,
                chat_id,
            )
            return
        sender = self._sender(message)
        assert sender is not None  # checked by _handle_message
        await self._emit(
            DeleteMessage(
                event_id=f"telegram:update:{update_id}",
                chat_id=str(chat_id),
                sender=sender,
                timestamp=message.date,
                target=_ref(target),
            )
        )
        try:
            await self.delete_message(_ref(message))
        except BridgeError as exc:
            log.warning(
                "Could not delete the /delete command %s in Telegram chat %s"
                " (does the bot have the right to delete messages?): %s",
                message.message_id,
                chat_id,
                exc,
            )

    async def _may_delete(self, command: Message, target: Message) -> bool:
        """Return True if the sender of `command` may delete `target`.

        Allowed are the original sender (the same user, or the same chat
        for anonymous admins and channel posts), anonymous admins of the
        group, the owner and admins with the right to delete messages.
        """
        if command.sender_chat is not None:
            if command.sender_chat.id == command.chat_id:
                # Anonymous group admin
                return True
            return (
                target.sender_chat is not None
                and target.sender_chat.id == command.sender_chat.id
            )
        user = command.from_user
        if user is None:
            return False
        if (
            target.sender_chat is None
            and target.from_user is not None
            and target.from_user.id == user.id
        ):
            return True
        return user.id in await self._deleting_admins(command.chat_id)

    async def _deleting_admins(self, chat_id: int) -> frozenset[int]:
        """Return the IDs of the users who may delete messages in `chat_id`.

        These are the owner and the admins with the right to delete
        messages. The list is cached for `ADMIN_CACHE_SECONDS`, so that a
        flood of `/delete` commands costs at most one API call per chat
        and period, instead of one per command; rights changes apply
        after that time.
        """
        now = time.monotonic()
        cached = self._admin_cache.get(chat_id)
        if cached is not None and cached[0] > now:
            return cached[1]
        with _api_errors(f"get admins of {chat_id}"):
            members = await self.bot.get_chat_administrators(chat_id)
        admins = frozenset(
            member.user.id
            for member in members
            if member.status == ChatMemberStatus.OWNER
            or (
                member.status == ChatMemberStatus.ADMINISTRATOR
                and bool(getattr(member, "can_delete_messages", False))
            )
        )
        self._admin_cache[chat_id] = (now + ADMIN_CACHE_SECONDS, admins)
        return admins

    async def _handle_edit(self, update_id: int, message: Message) -> None:
        """Handle an edited message; only text and captions are bridged."""
        sender = self._sender(message)
        if sender is None:
            return
        text = message.text if message.text is not None else message.caption
        if text is None:
            # e.g. live location updates or replaced media without caption
            log.debug("Ignoring edit of message %s without text", message.message_id)
            return
        styles, mentions = self._parse_entities(message)
        await self._flush_chat_albums(message.chat_id)
        await self._emit(
            EditMessage(
                event_id=f"telegram:update:{update_id}",
                chat_id=str(message.chat_id),
                sender=sender,
                timestamp=message.edit_date or message.date,
                target=_ref(message),
                text=text,
                styles=styles,
                mentions=mentions,
            )
        )

    async def _handle_reaction(
        self, update_id: int, reaction: MessageReactionUpdated
    ) -> None:
        """Handle a reaction change as a set of removed and added emoji."""
        if reaction.user is not None:
            if reaction.user.is_bot:
                return
            self._remember_user(reaction.user, reaction.chat.id)
            sender = _user_sender(reaction.user)
        elif reaction.actor_chat is not None:
            sender = _chat_sender(reaction.actor_chat)
        else:
            log.debug("Ignoring reaction update %s without actor", update_id)
            return
        await self._flush_chat_albums(reaction.chat.id)
        old = self._reaction_emoji(reaction.old_reaction)
        new = self._reaction_emoji(reaction.new_reaction)
        target = MessageRef(
            platform=Platform.TELEGRAM,
            chat_id=str(reaction.chat.id),
            message_id=str(reaction.message_id),
        )
        changes = [(emoji, True) for emoji in old if emoji not in new] + [
            (emoji, False) for emoji in new if emoji not in old
        ]
        for emoji, remove in changes:
            sign = "-" if remove else "+"
            await self._emit(
                Reaction(
                    event_id=f"telegram:update:{update_id}:{sign}{emoji}",
                    chat_id=target.chat_id,
                    sender=sender,
                    timestamp=reaction.date,
                    target=target,
                    emoji=emoji,
                    remove=remove,
                )
            )

    @staticmethod
    def _reaction_emoji(reactions: Sequence[Any]) -> list[str]:
        """Return the plain emoji reactions; custom/paid ones are skipped."""
        emoji = []
        for reaction in reactions:
            if isinstance(reaction, ReactionTypeEmoji):
                emoji.append(reaction.emoji)
            else:
                log.debug("Ignoring unsupported reaction type %s", reaction.type)
        return emoji

    def _parse_entities(
        self, message: Message
    ) -> tuple[list[TextStyle], list[Mention]]:
        """Map the text or caption entities of `message` to styles/mentions."""
        if message.text is not None:
            entities = message.entities
            parse = message.parse_entity
        else:
            entities = message.caption_entities
            parse = message.parse_caption_entity
        styles = []
        mentions = []
        for entity in entities:
            kind = ENTITY_TO_STYLE.get(entity.type)
            if kind is not None:
                value = None
                if kind is StyleKind.LINK:
                    value = entity.url
                elif kind is StyleKind.CODE_BLOCK:
                    value = entity.language
                styles.append(TextStyle(entity.offset, entity.length, kind, value))
            elif entity.type == MessageEntity.TEXT_MENTION and entity.user is not None:
                self._remember_user(entity.user, message.chat_id)
                mentions.append(
                    Mention(entity.offset, entity.length, _user_sender(entity.user))
                )
            elif entity.type == MessageEntity.MENTION:
                username = parse(entity).removeprefix("@").lower()
                user = self._users.get(username)
                if user is not None:
                    self._users.move_to_end(username)
                if user is not None:
                    mentions.append(Mention(entity.offset, entity.length, user))
        return styles, mentions

    async def _build_new_message(
        self, update_id: int, messages: list[Message]
    ) -> NewMessage | None:
        """Build one `NewMessage` from a message or all parts of an album.

        Returns None if there is nothing to bridge, e.g. service messages.
        """
        first = messages[0]
        sender = self._sender(first)
        if sender is None:
            return None
        # In albums, the caption is usually on the first part, but may be on
        # any; use the first one found
        text_message = next(
            (m for m in messages if m.text is not None or m.caption is not None),
            None,
        )
        text = ""
        styles: list[TextStyle] = []
        mentions: list[Mention] = []
        if text_message is not None:
            text = (
                text_message.text
                if text_message.text is not None
                else (text_message.caption)
            )
            styles, mentions = self._parse_entities(text_message)
        attachments = []
        chat_filter = self.chat_filter
        filtered = chat_filter is not None and not chat_filter(str(first.chat_id))
        if filtered:
            # Never download media from chats which are not bridged; the
            # event is still delivered, so that the core can log it
            log.debug("Not downloading media from unbridged chat %s", first.chat_id)
        else:
            for message in messages:
                attachment = await self._download(message)
                if attachment is not None:
                    attachments.append(attachment)
        location = None
        if first.venue is not None:
            venue = first.venue
            location = Location(
                latitude=venue.location.latitude,
                longitude=venue.location.longitude,
                title=venue.title,
                address=venue.address,
            )
        elif first.location is not None:
            location = Location(
                latitude=first.location.latitude, longitude=first.location.longitude
            )
        contact = None
        if first.contact is not None:
            contact = Contact(
                name=" ".join(
                    part
                    for part in (first.contact.first_name, first.contact.last_name)
                    if part
                ),
                phone_number=first.contact.phone_number,
                vcard=first.contact.vcard,
            )
        poll = None
        if first.poll is not None:
            poll = Poll(
                question=first.poll.question,
                options=tuple(option.text for option in first.poll.options),
                multiple_answers=first.poll.allows_multiple_answers,
            )
        # Media of filtered chats still yields an (empty) event for logging
        has_media = filtered and any(_media_spec(m) is not None for m in messages)
        if not (text or attachments or location or contact or poll or has_media):
            return None
        reply_to, reply_preview = self._reply_info(first)
        return NewMessage(
            event_id=f"telegram:update:{update_id}",
            chat_id=str(first.chat_id),
            sender=sender,
            timestamp=first.date,
            source=_ref(first),
            extra_sources=[_ref(m) for m in messages[1:]],
            text=text,
            styles=styles,
            mentions=mentions,
            attachments=attachments,
            reply_to=reply_to,
            reply_preview=reply_preview,
            location=location,
            contact=contact,
            poll=poll,
        )

    def _reply_info(self, message: Message) -> tuple[MessageRef | None, str | None]:
        """Return the reply reference and preview text of `message`."""
        reply = message.reply_to_message
        if reply is None:
            return None, None
        if reply.forum_topic_created is not None:
            # Messages in forum topics "reply" to the topic creation message
            return None, None
        self._remember_user(reply.from_user, message.chat_id)
        preview = message.quote.text if message.quote is not None else _preview(reply)
        return _ref(reply), preview

    async def _download(self, message: Message) -> Attachment | None:
        """Download the media of `message` to the media dir.

        Files above the size limit are not downloaded; the attachment then
        has no path, so that the receiving side sends a placeholder.
        """
        spec = _media_spec(message)
        if spec is None:
            return None
        attachment = Attachment(
            kind=spec.kind,
            path=None,
            filename=_cap_filename(Path(spec.filename).name) if spec.filename else None,
            content_type=spec.content_type,
            size=spec.size,
            emoji=spec.emoji,
            width=spec.width,
            height=spec.height,
            duration=round(spec.duration) if spec.duration is not None else None,
        )
        if spec.size is not None and spec.size > self.max_download_size:
            log.warning(
                "Not downloading %s in message %s: %d bytes exceeds limit of %d",
                spec.kind.value,
                message.message_id,
                spec.size,
                self.max_download_size,
            )
            return attachment
        action = f"download {spec.kind.value} in message {message.message_id}"
        path: Path | None = None
        try:
            # Transient errors propagate, so that the batch is fetched again
            with _api_errors(action):
                tg_file = await self.bot.get_file(spec.file_id)
                if (
                    tg_file.file_size is not None
                    and tg_file.file_size > self.max_download_size
                ):
                    log.warning(
                        "Not downloading %s: %d bytes exceeds limit of %d",
                        action,
                        tg_file.file_size,
                        self.max_download_size,
                    )
                    attachment.size = tg_file.file_size
                    return attachment
                suffix = _safe_suffix(tg_file.file_path, spec.filename)
                # Never use sender provided names for local paths
                path = self.media_dir / (
                    f"tg_{message.chat_id}_{message.message_id}_"
                    f"{spec.file_unique_id}{suffix}"
                )
                await tg_file.download_to_drive(path)
                path.chmod(0o600)
                size = path.stat().st_size
        except PermanentError as exc:
            # e.g. "file is too big"
            log.warning("Failed to %s: %s", action, exc)
            _remove_file(path)
            return attachment
        except TransientError as exc:
            _remove_file(path)
            failures = self._download_failures.get(spec.file_unique_id, 0) + 1
            self._download_failures[spec.file_unique_id] = failures
            self._media_problem = "media downloads failing"
            if failures < MAX_DOWNLOAD_FAILURES:
                raise
            log.warning("Giving up to %s after %d attempts: %s", action, failures, exc)
            del self._download_failures[spec.file_unique_id]
            return attachment
        except OSError as exc:
            log.warning("Failed to %s: %s", action, exc)
            _remove_file(path)
            return attachment
        if size > self.max_download_size:
            # PTB cannot cap a download while streaming; check afterwards
            log.warning(
                "Discarding %s: %d bytes exceeds limit of %d",
                action,
                size,
                self.max_download_size,
            )
            _remove_file(path)
            attachment.size = size
            return attachment
        self._download_failures.pop(spec.file_unique_id, None)
        attachment.path = path
        if attachment.size is None:
            attachment.size = size
        if attachment.content_type is None:
            attachment.content_type = mimetypes.guess_type(path.name)[0]
        if attachment.filename is None:
            attachment.filename = f"{spec.kind.value}{suffix}"
        return attachment

    ### Albums

    def _add_to_album(self, update_id: int, message: Message) -> None:
        """Add an album part and (re)start the album's flush timer."""
        key = (message.chat_id, message.media_group_id)
        album = self._albums.get(key)
        if album is None:
            album = self._albums[key] = _Album(update_id=update_id)
        album.messages.append(message)
        album.update_ids.append(update_id)
        if album.timer is not None:
            album.timer.cancel()
        album.timer = asyncio.create_task(self._album_timer(key))
        album.timer.add_done_callback(self._album_timer_done)

    async def _album_timer(self, key: tuple[int, str]) -> None:
        """Flush an album after the album delay has passed."""
        await asyncio.sleep(self.settings.album_delay)
        async with self._lock:
            try:
                await self._flush_album(key)
            except (_BatchFailure, TransientError) as exc:
                # Let the polling loop redeliver the batch
                self._batch_error = exc
                self._progress.set()
            except Exception as exc:
                # Never let the timer die silently: the album stays buffered
                # and the polling loop retries (and eventually skips) it
                album = self._albums.get(key)
                update_ids = album.update_ids if album is not None else []
                failure = _BatchFailure("Failed to process Telegram album", update_ids)
                failure.__cause__ = exc
                self._processing_problem = "album processing failing"
                self._batch_error = failure
                self._progress.set()

    @staticmethod
    def _album_timer_done(task: asyncio.Task) -> None:
        """Log failures of album flush tasks."""
        if task.cancelled():
            return
        exc = task.exception()
        if exc is not None:
            log.error("Failed to forward Telegram album", exc_info=exc)

    async def _flush_album(self, key: tuple[int, str]) -> None:
        """Emit one buffered album; the caller must hold the lock.

        The album stays buffered (so the batch is not confirmed) until its
        event was handed to the sink; on failure, it is left for the batch
        reset.
        """
        album = self._albums.get(key)
        if album is None:
            return
        if album.timer is not None and album.timer is not asyncio.current_task():
            album.timer.cancel()
        messages = sorted(album.messages, key=lambda m: m.message_id)
        try:
            event = await self._build_new_message(album.update_id, messages)
            if event is not None:
                await self._emit(event, album.update_ids)
        except _BatchFailure, TransientError:
            raise
        except Exception as exc:
            # Attribute unexpected failures to the album's updates, also when
            # the flush is triggered by a later message of the chat
            self._processing_problem = "album processing failing"
            raise _BatchFailure(
                "Failed to process Telegram album", album.update_ids
            ) from exc
        del self._albums[key]
        self._progress.set()

    async def _flush_chat_albums(self, chat_id: int) -> None:
        """Emit all buffered albums of a chat, keeping the message order."""
        for key in [key for key in self._albums if key[0] == chat_id]:
            await self._flush_album(key)

    ### Sending

    async def send_message(
        self, chat_id: str, message: OutgoingMessage
    ) -> list[MessageRef]:
        """Send a message and return refs to all created messages.

        The ref of the message carrying the caption or the (first part of
        the) text comes first, the others follow in send order.

        A message can need several Bot API calls (albums, split text):

        - `TransientError` part-way: with an `idempotency_key`, the parts
          already delivered are remembered, and a retry with the same key
          only sends the remaining parts; without a key, the error is just
          re-raised (a retry sends everything again)
        - `PermanentError` part-way: the delivered parts are kept and
          logged, the progress is dropped and the error is raised
        - if the chat does not allow a kind of media ("not enough rights to
          send photos"), and nothing was delivered yet, the message is sent
          once more as text only, with a placeholder line per attachment
        """
        chat = _chat_int(chat_id)
        entities = styles_to_entities(message.styles, message.mentions)
        reply = None
        if message.reply_to is not None:
            reply = ReplyParameters(
                message_id=_message_int(message.reply_to),
                allow_sending_without_reply=True,
            )
        files = []
        for attachment in message.attachments:
            if attachment.path is None:
                log.warning(
                    "Skipping %s attachment without file (size %s)",
                    attachment.kind.value,
                    attachment.size,
                )
            else:
                files.append(attachment)
        # Whitespace-only text counts as empty (split_text drops it)
        text = message.text if message.text.strip() else ""
        if not files and not text:
            raise PermanentError("empty message: no text and no attachments")
        if files:
            steps = self._plan_attachments(chat, files, text, entities, reply)
        else:
            steps = self._plan_text(chat, text, entities, reply)
        key = message.idempotency_key
        done = self._send_progress.pop(key, None) if key is not None else None
        if done is None:
            done = []
        elif done:
            log.info(
                "Resuming send %s after %d of %d parts", key, len(done), len(steps)
            )
        try:
            with _api_errors(f"send to {chat_id}"):
                for step in steps[len(done) :]:
                    done.append(await step.send())
        except TransientError:
            if key is not None and done:
                self._send_progress[key] = done
                while len(self._send_progress) > _SEND_PROGRESS_MEMORY:
                    self._send_progress.popitem(last=False)
            raise
        except _MediaNotAllowedError as exc:
            if done:
                self._log_partial(chat_id, done)
                raise PermanentError(str(exc)) from exc
            log.warning("%s; sending text with placeholders instead", exc)
            return await self.send_message(chat_id, _without_media(message, files))
        except PermanentError:
            if done:
                self._log_partial(chat_id, done)
            raise
        sent: list[Message] = []
        primary = 0
        for step, messages in zip(steps, done, strict=True):
            if step.primary:
                primary = len(sent)
            sent.extend(messages)
        ordered = [sent[primary], *sent[:primary], *sent[primary + 1 :]]
        return [_ref(m) for m in ordered]

    @staticmethod
    def _log_partial(chat_id: str, done: list[list[Message]]) -> None:
        """Log the parts of a failed multi-part send which were delivered."""
        log.error(
            "Message to %s only partially sent, keeping %s",
            chat_id,
            [m.message_id for messages in done for m in messages],
        )

    def _plan_text(
        self,
        chat: int,
        text: str,
        entities: list[MessageEntity],
        reply: ReplyParameters | None,
    ) -> list[_SendStep]:
        """Plan sending text, split into several messages if too long.

        The first chunk is the primary (text bearing) step.
        """
        steps = []
        for chunk, chunk_entities in split_text(text, entities, MAX_TEXT_LENGTH):

            async def send(
                entities: list[MessageEntity],
                chunk: str = chunk,
                reply: ReplyParameters | None = reply,
            ) -> list[Message]:
                return [
                    await self.bot.send_message(
                        chat_id=chat,
                        text=chunk,
                        entities=entities or None,
                        reply_parameters=reply,
                    )
                ]

            steps.append(_SendStep(send, chunk_entities, primary=not steps))
            reply = None
        return steps

    def _plan_attachments(
        self,
        chat: int,
        files: list[Attachment],
        text: str,
        entities: list[MessageEntity],
        reply: ReplyParameters | None,
    ) -> list[_SendStep]:
        """Plan sending attachments, grouped into albums where possible.

        The text becomes the caption of the first album or file, if it fits
        the caption limit; otherwise it is sent as a separate message after
        the media. The step carrying the caption or the (first part of the)
        text is marked as primary.
        """
        caption_fits = bool(text) and utf16_len(text) <= MAX_CAPTION_LENGTH
        caption_pending = bool(text)
        steps = []
        for unit in self._group_attachments(files):
            caption = None
            if (
                caption_pending
                and caption_fits
                and unit[0].kind not in _NO_CAPTION_KINDS
            ):
                caption = text
                caption_pending = False

            async def send(
                entities: list[MessageEntity],
                unit: list[Attachment] = unit,
                caption: str | None = caption,
                reply: ReplyParameters | None = reply,
            ) -> list[Message]:
                if len(unit) == 1:
                    return [
                        await self._send_file(chat, unit[0], caption, entities, reply)
                    ]
                return await self._send_group(chat, unit, caption, entities, reply)

            steps.append(
                _SendStep(
                    send,
                    entities if caption is not None else [],
                    primary=caption is not None,
                )
            )
            reply = None
        if caption_pending:
            steps.extend(self._plan_text(chat, text, entities, reply))
        return steps

    @staticmethod
    def _group_attachments(files: list[Attachment]) -> list[list[Attachment]]:
        """Group attachments into media groups, in order of appearance.

        Photos and videos can share a group, documents and audio files are
        grouped by kind, all other kinds are sent individually. Groups are
        limited to 10 items.
        """
        groups: dict[str | int, list[Attachment]] = {}
        for index, attachment in enumerate(files):
            key: str | int = _MEDIA_GROUP_KEYS.get(attachment.kind, index)
            groups.setdefault(key, []).append(attachment)
        units = []
        for group in groups.values():
            for start in range(0, len(group), MAX_MEDIA_GROUP_SIZE):
                units.append(group[start : start + MAX_MEDIA_GROUP_SIZE])
        return units

    async def _send_file(
        self,
        chat: int,
        attachment: Attachment,
        caption: str | None,
        entities: list[MessageEntity],
        reply: ReplyParameters | None,
    ) -> Message:
        """Send a single attachment with an optional caption."""
        data = await _read_file(attachment.path)
        filename = attachment.filename or attachment.path.name
        common: dict[str, Any] = {"chat_id": chat, "reply_parameters": reply}
        captioned: dict[str, Any] = dict(common, filename=filename)
        if caption is not None:
            captioned["caption"] = caption
            captioned["caption_entities"] = entities or None
        bot = self.bot
        match attachment.kind:
            case AttachmentKind.PHOTO:
                return await bot.send_photo(photo=data, **captioned)
            case AttachmentKind.VIDEO:
                return await bot.send_video(
                    video=data,
                    width=attachment.width,
                    height=attachment.height,
                    duration=attachment.duration,
                    **captioned,
                )
            case AttachmentKind.ANIMATION:
                return await bot.send_animation(animation=data, **captioned)
            case AttachmentKind.AUDIO:
                return await bot.send_audio(audio=data, **captioned)
            case AttachmentKind.VOICE:
                return await bot.send_voice(voice=data, **captioned)
            case AttachmentKind.VIDEO_NOTE:
                return await bot.send_video_note(
                    video_note=data, filename=filename, **common
                )
            case AttachmentKind.STICKER:
                suffix = Path(filename).suffix.lower()
                if suffix in _STICKER_SUFFIXES:
                    return await bot.send_sticker(
                        sticker=data, emoji=attachment.emoji, **common
                    )
                return await bot.send_photo(photo=data, **captioned)
            case AttachmentKind.DOCUMENT:
                return await bot.send_document(document=data, **captioned)
        raise PermanentError(f"unsupported attachment kind: {attachment.kind}")

    async def _send_group(
        self,
        chat: int,
        unit: list[Attachment],
        caption: str | None,
        entities: list[MessageEntity],
        reply: ReplyParameters | None,
    ) -> list[Message]:
        """Send several attachments as one media group."""
        media = []
        for index, attachment in enumerate(unit):
            data = await _read_file(attachment.path)
            kwargs: dict[str, Any] = {
                "filename": attachment.filename or attachment.path.name
            }
            if index == 0 and caption is not None:
                kwargs["caption"] = caption
                kwargs["caption_entities"] = entities or None
            match attachment.kind:
                case AttachmentKind.PHOTO:
                    media.append(InputMediaPhoto(data, **kwargs))
                case AttachmentKind.VIDEO:
                    media.append(InputMediaVideo(data, **kwargs))
                case AttachmentKind.AUDIO:
                    media.append(InputMediaAudio(data, **kwargs))
                case AttachmentKind.DOCUMENT:
                    media.append(InputMediaDocument(data, **kwargs))
                case _:
                    raise PermanentError(
                        f"attachment kind {attachment.kind} cannot be grouped"
                    )
        return list(
            await self.bot.send_media_group(
                chat_id=chat, media=media, reply_parameters=reply
            )
        )

    async def edit_message(self, target: MessageRef, message: OutgoingMessage) -> None:
        """Replace the text or caption of a message sent by the bridge.

        Tries to edit the text first and falls back to the caption if the
        message has no text. Edits cannot add messages, so texts above the
        length limit are cut off (with a warning).
        """
        chat = _chat_int(target.chat_id)
        message_id = _message_int(target)
        entities = styles_to_entities(message.styles, message.mentions)
        if not message.text.strip():
            log.debug("Skipping edit of %s to empty text", target)
            return
        with _api_errors(f"edit {target.chat_id}/{target.message_id}"):
            text, text_entities = split_text(message.text, entities, MAX_TEXT_LENGTH)[0]

            async def edit_text(entities: list[MessageEntity]) -> list[Message]:
                await self.bot.edit_message_text(
                    text=text,
                    chat_id=chat,
                    message_id=message_id,
                    entities=entities or None,
                )
                return []

            async def edit_caption(entities: list[MessageEntity]) -> list[Message]:
                await self.bot.edit_message_caption(
                    chat_id=chat,
                    message_id=message_id,
                    caption=caption,
                    caption_entities=entities or None,
                )
                return []

            caption, caption_entities = split_text(
                message.text, entities, MAX_CAPTION_LENGTH
            )[0]
            try:
                _warn_if_cut(message.text, MAX_TEXT_LENGTH, target)
                await _entity_fallback(edit_text, text_entities)
            except BadRequest as exc:
                if _is_not_modified(exc):
                    return
                if "no text in the message" not in exc.message.lower():
                    raise
                try:
                    _warn_if_cut(message.text, MAX_CAPTION_LENGTH, target)
                    await _entity_fallback(edit_caption, caption_entities)
                except BadRequest as caption_exc:
                    if not _is_not_modified(caption_exc):
                        raise

    async def delete_message(self, target: MessageRef) -> None:
        """Delete a message sent by the bridge (or any, if bot is admin)."""
        chat = _chat_int(target.chat_id)
        message_id = _message_int(target)
        with _api_errors(f"delete {target.chat_id}/{target.message_id}"):
            try:
                await self.bot.delete_message(chat_id=chat, message_id=message_id)
            except BadRequest as exc:
                if "message to delete not found" not in exc.message.lower():
                    raise
                log.debug("Message %s/%s already deleted", chat, message_id)

    async def send_reaction(
        self,
        target: MessageRef,
        emoji: str,
        remove: bool = False,
        *,
        sender_id: str | None = None,
    ) -> bool:
        """Set or remove the bot's reaction on a message.

        A bot can set only one reaction per message, and only from the
        standard reaction set. The side tracks per message which user's
        reaction (`sender_id`, the reacting user on the other platform) is
        currently the native one (LRU, at most 10000 messages).

        Adding returns False, so that the core emulates the reaction, if
        the emoji is not allowed (or rejected by the chat), or if another
        reaction already is the native one. Removing clears the native
        reaction only if it is this emoji set for this user; untracked
        messages (e.g. after a restart) are left alone and return True.
        Removing a reaction which is not the native one returns False.
        """
        chat = _chat_int(target.chat_id)
        message_id = _message_int(target)
        key = (chat, message_id)
        native = normalize_reaction(emoji)
        current = self._bot_reactions.get(key)
        if remove:
            if current is None:
                log.debug("No native reaction tracked for %s, not clearing", key)
                return True
            if native is None or current != (native, sender_id):
                return False
            reaction: list[ReactionTypeEmoji] = []
        elif native is None:
            return False
        elif current is not None:
            # Only one native reaction per message; same one again is a no-op
            return current == (native, sender_id)
        else:
            reaction = [ReactionTypeEmoji(native)]
        with _api_errors(f"react on {target.chat_id}/{target.message_id}"):
            try:
                await self.bot.set_message_reaction(
                    chat_id=chat, message_id=message_id, reaction=reaction
                )
            except BadRequest as exc:
                if "reaction_invalid" in exc.message.lower() and not remove:
                    log.info("Reaction %s not allowed in chat %s", emoji, chat)
                    return False
                raise
        if remove:
            del self._bot_reactions[key]
        else:
            self._bot_reactions[key] = (native, sender_id)
            self._bot_reactions.move_to_end(key)
            while len(self._bot_reactions) > _REACTION_MEMORY:
                self._bot_reactions.popitem(last=False)
        return True

    ### Helpers for the CLI

    async def check_bot(self) -> dict[str, Any]:
        """Return information about the bot account.

        `can_read_all_group_messages` is True if privacy mode is disabled.
        """
        with _api_errors("check bot"):
            async with self._session():
                me = await self.bot.get_me()
        return {
            "id": me.id,
            "username": me.username,
            "name": me.full_name,
            "can_join_groups": bool(me.can_join_groups),
            "can_read_all_group_messages": bool(me.can_read_all_group_messages),
        }

    async def check_chat(self, chat_id: int | str) -> dict[str, Any]:
        """Return the bot's status and rights in a chat.

        `can_read_messages` is True if the bot sees all messages (privacy
        mode disabled or bot is admin); `can_delete_messages` and
        `is_admin` are needed for deletions and reaction updates;
        `can_send_messages` is False if the bot left, was removed or may
        not post.
        """
        chat = _chat_int(str(chat_id))
        with _api_errors(f"check chat {chat_id}"):
            async with self._session():
                me = await self.bot.get_me()
                info = await self.bot.get_chat(chat)
                member = await self.bot.get_chat_member(chat, me.id)
        is_admin = member.status in (
            ChatMemberStatus.ADMINISTRATOR,
            ChatMemberStatus.OWNER,
        )
        return {
            "id": info.id,
            "title": info.effective_name,
            "type": info.type,
            "status": member.status,
            "is_admin": is_admin,
            "can_delete_messages": bool(getattr(member, "can_delete_messages", False))
            or member.status == ChatMemberStatus.OWNER,
            "can_read_messages": is_admin or bool(me.can_read_all_group_messages),
            "can_send_messages": _can_send(info, member),
        }

    async def chat_available(self, chat_id: str) -> bool:
        """Check whether the bot can post to `chat_id`.

        Returns False if the chat is gone or the bot is not (or no longer)
        a member with posting rights; raises `TransientError` on network
        problems.
        """
        try:
            info = await self.check_chat(chat_id)
        except ChatMigratedError as exc:
            log.info("Telegram chat %s was migrated: %s", chat_id, exc)
            return False
        except PermanentError as exc:
            if str(exc).startswith(CHAT_UNAVAILABLE):
                log.info("Telegram chat %s unavailable: %s", chat_id, exc)
                return False
            raise
        return info["can_send_messages"]

    async def recent_chats(self) -> list[dict[str, Any]]:
        """Return the chats found in the bot's pending updates.

        Uses getUpdates without confirming any update (no offset), so the
        updates stay queued for the bridge. This only works while the
        bridge is not running: Telegram allows a single getUpdates consumer
        and reports a conflict otherwise. Only chats with activity within
        the last 24 hours (the Bot API's update retention) are found.
        """
        if self._running:
            raise PermanentError("cannot list chats while the bridge is polling")
        with _api_errors("list recent chats"):
            async with self._session():
                updates = await self.bot.get_updates(
                    timeout=0, limit=100, allowed_updates=ALLOWED_UPDATES
                )
        chats: dict[int, dict[str, Any]] = {}
        for update in updates:
            chat = update.effective_chat
            if chat is not None and chat.id not in chats:
                chats[chat.id] = _chat_info(chat)
        return list(chats.values())


async def _read_file(path: Path) -> bytes:
    """Read an attachment file without blocking the event loop."""
    try:
        return await asyncio.to_thread(path.read_bytes)
    except OSError as exc:
        raise PermanentError(f"cannot read attachment {path.name}: {exc}") from exc


async def _entity_fallback(
    send: Callable[[list[MessageEntity]], Awaitable[list[Message]]],
    entities: list[MessageEntity],
) -> list[Message]:
    """Call `send(entities)`, retrying once without entities if rejected.

    Telegram rejects the whole message if a single entity is invalid
    (e.g. "can't parse entities"); sending the plain text is better than
    blocking the pair's queue with a message which can never be sent.
    """
    try:
        return await send(entities)
    except BadRequest as exc:
        if not entities or "entit" not in exc.message.lower():
            raise
        log.warning("Telegram rejected entities (%s), sending plain text", exc)
        return await send([])


def _warn_if_cut(text: str, limit: int, target: MessageRef) -> None:
    """Log a warning if an edit has to cut `text` to `limit`."""
    if utf16_len(text) > limit:
        log.warning(
            "Edit of %s/%s cut to %d characters",
            target.chat_id,
            target.message_id,
            limit,
        )


def _without_media(
    message: OutgoingMessage, files: list[Attachment]
) -> OutgoingMessage:
    """Return `message` as text only, with placeholders for its media."""
    lines = [
        MEDIA_NOT_ALLOWED.format(name=attachment.filename or attachment.kind.value)
        for attachment in files
    ]
    text = "\n".join([message.text, *lines]) if message.text else "\n".join(lines)
    return OutgoingMessage(
        text=text,
        styles=list(message.styles),
        mentions=list(message.mentions),
        reply_to=message.reply_to,
        # Own progress entry, distinct from the failed media send
        idempotency_key=(
            f"{message.idempotency_key}:text"
            if message.idempotency_key is not None
            else None
        ),
    )


def _can_send(chat: ChatFullInfo, member: ChatMember) -> bool:
    """Return True if the bot with membership `member` may post in `chat`."""
    match member.status:
        case ChatMemberStatus.LEFT | ChatMemberStatus.BANNED:
            return False
        case ChatMemberStatus.RESTRICTED:
            return bool(member.is_member and member.can_send_messages)
        case ChatMemberStatus.MEMBER:
            permissions = chat.permissions
            return permissions is None or permissions.can_send_messages is not False
    return True


def _is_not_modified(exc: BadRequest) -> bool:
    """Return True if `exc` says that an edit did not change anything."""
    return "message is not modified" in exc.message.lower()


__all__ = [
    "ALLOWED_REACTIONS",
    "ALLOWED_UPDATES",
    "BOT_API_DOWNLOAD_LIMIT",
    "TelegramSide",
    "normalize_reaction",
    "split_text",
    "styles_to_entities",
    "utf16_len",
]
