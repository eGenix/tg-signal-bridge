"""Signal side of the bridge, talking to a signal-cli JSON-RPC daemon.

Incoming `receive` notifications are validated and translated into bridge
events; outgoing messages are mapped to signal-cli `send`, `sendReaction`
and `remoteDelete` calls.

Notes on the signal-cli data model:

- messages are identified by `(author, sent timestamp in ms)`
- authors are referred to by UUID; the bridge account itself by its number,
  so that refs to messages sent by the bridge are stable
- mentions are U+FFFC placeholders in the text, replaced by "@Name" here
- offsets and lengths are UTF-16 code units
- long texts are turned into a long-text attachment by signal-cli itself

Privacy: phone numbers never leave this module towards the other side;
display names fall back to a neutral "Signal user xxxx" form, and log
messages mask numbers.

Timeouts of sending calls raise `TransientError`, so the core retries the
send. The first attempt may still have reached Signal, so a retry can
duplicate the message; duplicates are preferred over losses.
"""

import asyncio
import base64
import binascii
import contextlib
import hashlib
import logging
import mimetypes
import re
import secrets
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .config import SignalSettings
from .formatting import (
    SIGNAL_DOWNGRADES,
    SIGNAL_STYLES,
    normalize_mentions,
    sanitize_name,
    splice_text,
    utf16_len,
)
from .logs import safe_event_id
from .model import (
    Attachment,
    AttachmentKind,
    BridgeEvent,
    ChatFilter,
    Contact,
    DeleteMessage,
    EditMessage,
    EventSink,
    HealthStatus,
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
from .signal_rpc import (
    RateLimiter,
    SignalRpcClient,
    SignalRpcError,
    SignalRpcTimeout,
    classify_send_results,
    safe_text,
)

log = logging.getLogger(__name__)

### Constants

MB = 1024 * 1024

# Mention placeholder used by Signal in message texts
MENTION_PLACEHOLDER = "￼"

# Default minimum interval between two sends, in seconds
DEFAULT_SEND_INTERVAL = 0.5

# Sanity limits for incoming data
MAX_TEXT_LENGTH = 256 * 1024  # UTF-16 code units
MAX_RANGES = 1000  # mentions / styles per message
MAX_ATTACHMENTS = 100
MAX_EMOJI_LENGTH = 32  # code points; the core checks emoji strictly
MAX_NAME_LENGTH = 200
MAX_FILENAME_BYTES = 255  # UTF-8 bytes of the original file name metadata
MAX_POLL_OPTIONS = 100
MAX_EXPIRES_IN = 28 * 24 * 3600  # disappearing message timer cap, seconds

# Placeholder line for view-once media (not an emulation, so no note)
VIEW_ONCE_PLACEHOLDER = "[view-once media not forwarded]"
# Replacement for mention placeholders without a valid mention
UNKNOWN_MENTION = "@?"

# Native reactions remembered for the one-reaction-per-message slot
MAX_TRACKED_REACTIONS = 10_000

# Consecutive notification handling failures making the side unhealthy
MAX_HANDLER_FAILURES = 5

# Send timeouts: base + per MB of attachments, capped (seconds)
SEND_TIMEOUT_BASE = 60.0
SEND_TIMEOUT_PER_MB = 10.0
SEND_TIMEOUT_MAX = 300.0

# Base64 encoding overhead plus JSON framing, for the RPC line limit
LINE_SIZE_FACTOR = 1.4

# Chunk size for decoding base64 data to files (multiple of 4)
BASE64_CHUNK = 4 * 256 * 1024

# Signal style names <-> bridge styles
SIGNAL_STYLE_NAMES: dict[str, StyleKind] = {
    "BOLD": StyleKind.BOLD,
    "ITALIC": StyleKind.ITALIC,
    "SPOILER": StyleKind.SPOILER,
    "STRIKETHROUGH": StyleKind.STRIKETHROUGH,
    "MONOSPACE": StyleKind.MONOSPACE,
}
STYLE_KIND_NAMES: dict[StyleKind, str] = {v: k for k, v in SIGNAL_STYLE_NAMES.items()}

# Error message parts identifying group level problems
GROUP_ERROR_PATTERNS = re.compile(
    r"group not found|not a member|not allowed to send|unknown group"
    r"|group is terminated|group terminated|group was terminated",
    re.IGNORECASE,
)

_FILENAME_UNSAFE = re.compile(r"[^\w.\-]+")
_MIME_TYPE = re.compile(r"[A-Za-z0-9.+\-]+/[A-Za-z0-9.+\-]+", re.ASCII)
_FILE_SUFFIX = re.compile(r"\.[A-Za-z0-9]{1,10}", re.ASCII)


### Payload validation


class PayloadError(ValueError):
    """An incoming signal-cli payload is malformed."""


def _require(data: dict, key: str, kind: type | tuple[type, ...]) -> Any:
    """Return `data[key]`, checking that it exists and has type `kind`."""
    if key not in data:
        raise PayloadError(f"missing field {key!r}")
    return _check(key, data[key], kind)


def _optional(data: dict, key: str, kind: type | tuple[type, ...]) -> Any:
    """Return `data[key]` or None if missing/null, checking its type."""
    value = data.get(key)  # optional field per signal-cli JSON schema
    if value is None:
        return None
    return _check(key, value, kind)


def _check(key: str, value: Any, kind: type | tuple[type, ...]) -> Any:
    """Check the type of `value`; bools never count as ints.

    Strings get lone surrogates (possible via JSON escapes) replaced by
    U+FFFD, which keeps all UTF-16 offsets valid.
    """
    kinds = kind if isinstance(kind, tuple) else (kind,)
    if isinstance(value, bool) and bool not in kinds:
        raise PayloadError(f"field {key!r} has invalid type bool")
    if not isinstance(value, kinds):
        raise PayloadError(f"field {key!r} has invalid type {type(value).__name__}")
    if isinstance(value, str):
        return fix_surrogates(value)
    return value


def fix_surrogates(text: str) -> str:
    """Replace lone surrogates in `text` by U+FFFD."""
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        data = text.encode("utf-16-le", "surrogatepass")
        return data.decode("utf-16-le", "replace")
    return text


def neutral_name(user_id: str) -> str:
    """Return a display name for a user without exposing phone numbers."""
    return "Signal user " + hashlib.sha256(user_id.encode()).hexdigest()[:4]


def _timestamp(data: dict, key: str) -> int:
    """Return a required, positive millisecond timestamp."""
    value = _require(data, key, int)
    if value <= 0:
        raise PayloadError(f"field {key!r} is not a valid timestamp")
    return value


def _clip(text: str | None, limit: int) -> str | None:
    """Clip a short informational string (names, captions) to `limit` chars."""
    if text is None:
        return None
    return text[:limit]


def safe_filename(name: str | None) -> str | None:
    """Reduce a file name to a safe base name of at most 255 UTF-8 bytes.

    Only used as metadata; files on disk always get generated names. The
    extension is kept when shortening, cuts happen on code point
    boundaries.
    """
    if not name:
        return None
    base = name.replace("\\", "/").rsplit("/", 1)[-1]
    base = _FILENAME_UNSAFE.sub("_", base).strip("._")
    data = base.encode("utf-8")
    if len(data) > MAX_FILENAME_BYTES:
        stem, dot, ext = base.rpartition(".")
        if dot and stem and _FILE_SUFFIX.fullmatch("." + ext):
            keep = MAX_FILENAME_BYTES - len(ext) - 1
            base = stem.encode("utf-8")[:keep].decode("utf-8", "ignore") + "." + ext
        else:
            base = data[:MAX_FILENAME_BYTES].decode("utf-8", "ignore")
    return base or None


def _disk_suffix(content_type: str | None, filename: str | None) -> str:
    """Return a safe file suffix for a generated file name."""
    if content_type is not None:
        suffix = mimetypes.guess_extension(content_type)
        if suffix and _FILE_SUFFIX.fullmatch(suffix):
            return suffix
    if filename is not None:
        suffix = Path(filename).suffix
        if _FILE_SUFFIX.fullmatch(suffix):
            return suffix.lower()
    return ""


def _valid_content_type(content_type: str | None) -> str | None:
    """Return `content_type` if it is a plain ASCII MIME type, else None."""
    if content_type is not None and _MIME_TYPE.fullmatch(content_type):
        return content_type
    return None


def attachment_kind(content_type: str | None, voice_note: bool) -> AttachmentKind:
    """Map a MIME type to an attachment kind."""
    if content_type is None:
        return AttachmentKind.DOCUMENT
    if content_type == "image/gif":
        return AttachmentKind.ANIMATION
    major = content_type.split("/", 1)[0]
    if major == "image":
        return AttachmentKind.PHOTO
    if major == "video":
        return AttachmentKind.VIDEO
    if major == "audio":
        return AttachmentKind.VOICE if voice_note else AttachmentKind.AUDIO
    return AttachmentKind.DOCUMENT


def sticker_type(data: bytes) -> str | None:
    """Return the MIME type of sticker data, None for unsupported formats."""
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    return None


def _timestamp_to_datetime(timestamp: int) -> datetime:
    """Convert a millisecond timestamp to an aware datetime."""
    try:
        return datetime.fromtimestamp(timestamp / 1000, UTC)
    except (OverflowError, OSError, ValueError) as e:
        raise PayloadError(f"timestamp out of range: {timestamp}") from e


def _ref_text(ref: MessageRef) -> str:
    """Return `ref` as text for error messages, phone numbers masked."""
    return safe_event_id(str(ref))


def _ref_timestamp(ref: MessageRef) -> int:
    """Return the Signal timestamp of `ref`, checking the ref."""
    if ref.platform is not Platform.SIGNAL:
        raise PermanentError(f"not a Signal message ref: {_ref_text(ref)}")
    if not ref.message_id.isdigit():
        raise PermanentError(f"invalid Signal timestamp in ref: {_ref_text(ref)}")
    return int(ref.message_id)


### Side


class SignalSide:
    """`Side` implementation for Signal via the signal-cli JSON-RPC daemon."""

    platform: Platform = Platform.SIGNAL
    # Set by the core: True for chat IDs of enabled pairs; no downloads for
    # other chats. None accepts all chats.
    chat_filter: ChatFilter | None = None
    settings: SignalSettings | None = None
    # Directory for downloaded attachments
    media_dir: Path | None = None
    client: SignalRpcClient | None = None
    # Largest attachment to download, in bytes (default: from settings)
    max_download_size: int = 25 * MB
    # Send timeout: base seconds + seconds per MB of attachments, capped
    send_timeout_base: float = SEND_TIMEOUT_BASE
    send_timeout_per_mb: float = SEND_TIMEOUT_PER_MB
    send_timeout_max: float = SEND_TIMEOUT_MAX
    # UUID of the bridge account, learned from listAccounts
    own_uuid: str | None = None
    _sink: EventSink | None = None
    # Shared send rate limiter (set in the constructor)
    _limiter: RateLimiter | None = None
    # Signal UUID/number -> last seen display name (dict, set in constructor)
    _names: dict[str, str] | None = None
    # (chat ID, timestamp, author) -> (sender ID, emoji) of the native
    # reaction the bridge account holds on that message (dict, set in the
    # constructor)
    _reactions: dict[tuple[str, str, str], tuple[str | None, str]] | None = None
    # Files written while parsing the current notification (list, set in
    # the constructor); removed again if parsing fails
    _written: list[Path] | None = None
    _uuid_task: asyncio.Task | None = None
    # True between start() and stop_receiving()
    _receiving: bool = False

    def __init__(
        self,
        settings: SignalSettings,
        media_dir: Path,
        client: SignalRpcClient | None = None,
        *,
        max_download_size: int | None = None,
        send_interval: float = DEFAULT_SEND_INTERVAL,
    ) -> None:
        """Create the Signal side.

        Args:
            settings: Signal settings (account, daemon address)
            media_dir: directory for downloaded attachments
            client: RPC client to use; created from the settings if None
            max_download_size: largest attachment to download in bytes;
                defaults to the settings' max attachment size
            send_interval: minimum seconds between two sends
        """
        self.settings = settings
        self.media_dir = media_dir
        if max_download_size is not None:
            self.max_download_size = max_download_size
        else:
            self.max_download_size = settings.max_attachment_size_mb * MB
        if client is None:
            client = SignalRpcClient(
                settings.rpc_host,
                settings.rpc_port,
                account=settings.account,
                # getAttachment answers carry the whole file base64 encoded
                max_line_size=int(self.max_download_size * LINE_SIZE_FACTOR) + MB,
            )
        self.client = client
        self._limiter = RateLimiter(send_interval)
        self._names = {}
        self._written = []
        self._reactions = {}

    @property
    def account(self) -> str:
        """The bridge account number."""
        return self.settings.account

    ### Lifecycle

    async def start(self, sink: EventSink) -> None:
        """Connect (retrying in the background) and subscribe to messages."""
        self._sink = sink
        self.media_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.media_dir.chmod(0o700)
        self._receiving = True
        self.client.set_notification_handler(self._handle_notification)
        await self.client.connect(wait=False, subscribe=True)
        self._uuid_task = asyncio.create_task(
            self._learn_own_uuid(), name="signal-own-uuid"
        )

    async def stop_receiving(self) -> None:
        """Stop delivering events to the sink; sending keeps working.

        Ends the signal-cli receive subscription first, so that new messages
        stay queued on the Signal server. signal-cli answers the
        unsubscribe call only after its receive thread has finished, so
        an envelope it was processing at that moment arrives before the
        answer; it is still passed to the sink, together with everything
        else received up to then. Notifications arriving afterwards are
        dropped with a warning.
        """
        if not self._receiving:
            return
        try:
            await self.client.unsubscribe()
        except (TransientError, SignalRpcError) as e:
            log.warning("ending the Signal receive subscription failed: %s", e)
        # deliver the notifications which arrived before the answer
        try:
            await self.client.drain_notifications()
        except TransientError as e:
            log.warning("delivering queued Signal messages failed: %s", e)
        self._receiving = False
        log.info("stopped receiving Signal messages")

    async def stop(self) -> None:
        """Stop receiving and disconnect from the daemon."""
        await self.stop_receiving()
        if self._uuid_task is not None:
            self._uuid_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._uuid_task
            self._uuid_task = None
        await self.client.close()
        self._sink = None

    def acknowledge(self, event_id: str) -> None:
        """Mark an event as finished; a no-op for Signal.

        signal-cli has already removed a message from the Signal server
        when it delivers the `receive` notification, so there is nothing
        left to confirm upstream. Messages in flight during a crash can get
        lost; the spec accepts this window (no content is stored at rest).
        """

    async def _connected_client(self) -> SignalRpcClient:
        """Return the client, connecting it once for helper (CLI) use."""
        if not self.client.connected and self._sink is None:
            await self.client.connect()
        return self.client

    async def _learn_own_uuid(self) -> None:
        """Look up the bridge account's UUID (for echo detection).

        Retries with backoff until learned; until then, own messages are
        recognized by the account number only.
        """
        delay = self.client.reconnect_delay
        while self.own_uuid is None:
            await self.client.wait_connected()
            try:
                accounts = await self.client.call("listAccounts")
            except (TransientError, SignalRpcError) as e:
                accounts = None
                log.info("looking up the account UUID failed: %s", e)
            for account in accounts if isinstance(accounts, list) else []:
                if isinstance(account, dict) and account.get("number") == self.account:
                    aci = account.get("aci")  # missing in older signal-cli
                    if isinstance(aci, str):
                        self.own_uuid = aci
            if self.own_uuid is None:
                await asyncio.sleep(delay)
                delay = min(delay * 2, self.client.max_reconnect_delay)

    ### Incoming

    async def _handle_notification(self, method: str, params: Any) -> None:
        """Translate a signal-cli notification and pass it to the sink."""
        if method != "receive":
            log.debug("ignoring signal-cli notification %s", method)
            return
        if not self._receiving:
            log.warning("dropping Signal message received after stop_receiving()")
            return
        self._written = []
        parsed = False
        try:
            event = await self._parse_receive(params)
            parsed = True
        except PayloadError as e:
            log.warning("ignoring malformed signal-cli message: %s", safe_text(e))
            return
        finally:
            if not parsed:
                self._remove_written()
        if event is None or self._sink is None:
            return
        delivered = False
        try:
            await self._sink(event)
            delivered = True
        finally:
            if not delivered:
                self._remove_written()

    def _remove_written(self) -> None:
        """Delete the files written for the current notification."""
        for path in self._written:
            path.unlink(missing_ok=True)
        self._written = []

    def _is_own(self, number: str | None, uuid: str | None) -> bool:
        """True if the address belongs to the bridge account."""
        return (number is not None and number == self.account) or (
            uuid is not None and uuid == self.own_uuid
        )

    def _author(self, number: str | None, uuid: str | None) -> str:
        """Return the author ID used in message refs."""
        if self._is_own(number, uuid):
            return self.account
        author = uuid or number
        if author is None:
            raise PayloadError("address without number and UUID")
        return author

    def _target_author(
        self, data: dict, number_key: str, uuid_key: str, legacy_key: str
    ) -> str | None:
        """Return the author of a referenced message, None if unknown.

        Prefers the UUID, then the number, then the deprecated legacy field
        (number or UUID). The bridge account always maps to its number.
        """
        number = _optional(data, number_key, str)
        uuid = _optional(data, uuid_key, str)
        legacy = _optional(data, legacy_key, str)
        if number is None and uuid is None and legacy:
            if legacy.startswith("+"):
                number = legacy
            else:
                uuid = legacy
        if number is None and uuid is None:
            log.warning("referenced message without author (%s)", uuid_key)
            return None
        return self._author(number, uuid)

    async def _parse_receive(self, params: Any) -> BridgeEvent | None:
        """Parse a `receive` notification into an event (None to ignore)."""
        if not isinstance(params, dict):
            raise PayloadError("params is not an object")
        # manual receive mode wraps the message in {"subscription", "result"}
        result = (
            _require(params, "result", dict) if "subscription" in params else params
        )
        account = _optional(result, "account", str)
        if account is None:
            log.warning("dropping signal-cli notification without account")
            return None
        if account != self.account:
            log.debug("ignoring message for other account %s", safe_event_id(account))
            return None
        if "exception" in result:
            error = result["exception"]
            kind = error.get("type") if isinstance(error, dict) else None
            log.warning("signal-cli receive error (type %s)", safe_text(kind))
        env = _optional(result, "envelope", dict)
        if env is None:
            return None
        number = _optional(env, "sourceNumber", str)
        uuid = _optional(env, "sourceUuid", str)
        if number is None and uuid is None:
            raise PayloadError("envelope without source")
        if self._is_own(number, uuid):
            log.debug("ignoring own message")
            return None
        if "syncMessage" in env:
            log.debug("ignoring sync message")
            return None
        timestamp = _timestamp(env, "timestamp")
        user_id = self._author(number, uuid)
        name = sanitize_name(
            _optional(env, "sourceName", str) or "", neutral_name(user_id)
        )
        self._names[user_id] = name
        # the phone number is not passed on (no username)
        sender = Sender(Platform.SIGNAL, user_id, name)
        if (edit := _optional(env, "editMessage", dict)) is not None:
            return self._parse_edit(edit, sender, timestamp)
        if (dm := _optional(env, "dataMessage", dict)) is not None:
            return await self._parse_data_message(dm, sender, timestamp)
        log.debug("ignoring envelope without content from %s", safe_event_id(user_id))
        return None

    def _group_id(self, dm: dict, sender: Sender) -> str | None:
        """Return the group ID of a data message, None for direct messages."""
        info = _optional(dm, "groupInfo", dict)
        if info is None:
            log.info("ignoring direct message from %s", safe_event_id(sender.user_id))
            return None
        group_id = _require(info, "groupId", str)
        if not group_id:
            raise PayloadError("empty group ID")
        return group_id

    def _base(self, kind: str, chat_id: str, sender: Sender, timestamp: int) -> dict:
        """Return the common event fields."""
        return {
            "event_id": f"signal:{sender.user_id}:{timestamp}:{kind}",
            "chat_id": chat_id,
            "sender": sender,
            "timestamp": _timestamp_to_datetime(timestamp),
        }

    def _parse_edit(
        self, edit: dict, sender: Sender, timestamp: int
    ) -> EditMessage | None:
        """Parse an editMessage."""
        target_ts = _timestamp(edit, "targetSentTimestamp")
        dm = _require(edit, "dataMessage", dict)
        chat_id = self._group_id(dm, sender)
        if chat_id is None:
            return None
        text, styles, mentions = self._parse_text(dm)
        return EditMessage(
            **self._base("edit", chat_id, sender, timestamp),
            target=MessageRef(Platform.SIGNAL, chat_id, str(target_ts), sender.user_id),
            text=text,
            styles=styles,
            mentions=mentions,
        )

    async def _parse_data_message(
        self, dm: dict, sender: Sender, timestamp: int
    ) -> BridgeEvent | None:
        """Parse a dataMessage into a new message, reaction or deletion."""
        chat_id = self._group_id(dm, sender)
        if chat_id is None:
            return None
        if (reaction := _optional(dm, "reaction", dict)) is not None:
            emoji = _require(reaction, "emoji", str)
            if not emoji or len(emoji) > MAX_EMOJI_LENGTH:
                raise PayloadError(f"invalid reaction emoji {emoji[:40]!r}")
            author = self._target_author(
                reaction, "targetAuthorNumber", "targetAuthorUuid", "targetAuthor"
            )
            target_ts = _timestamp(reaction, "targetSentTimestamp")
            return Reaction(
                **self._base("reaction", chat_id, sender, timestamp),
                target=MessageRef(Platform.SIGNAL, chat_id, str(target_ts), author),
                emoji=emoji,
                remove=bool(_optional(reaction, "isRemove", bool)),
            )
        if (delete := _optional(dm, "remoteDelete", dict)) is not None:
            target_ts = _timestamp(delete, "targetTimestamp")
            return DeleteMessage(
                **self._base("delete", chat_id, sender, timestamp),
                target=MessageRef(
                    Platform.SIGNAL, chat_id, str(target_ts), sender.user_id
                ),
            )
        # the sent timestamp identifies the message; envelope as fallback
        sent_ts = (
            timestamp if dm.get("timestamp") is None else _timestamp(dm, "timestamp")
        )
        text, styles, mentions = self._parse_text(dm)
        event = NewMessage(
            **self._base("message", chat_id, sender, timestamp),
            source=MessageRef(Platform.SIGNAL, chat_id, str(sent_ts), sender.user_id),
            text=text,
            styles=styles,
            mentions=mentions,
        )
        event.expires_in = self._expires_in(dm)
        if (quote := _optional(dm, "quote", dict)) is not None:
            quote_id = _timestamp(quote, "id")
            author = self._target_author(quote, "authorNumber", "authorUuid", "author")
            event.reply_to = MessageRef(Platform.SIGNAL, chat_id, str(quote_id), author)
            event.reply_preview = _clip(_optional(quote, "text", str), MAX_TEXT_LENGTH)
        attachments = _optional(dm, "attachments", list) or []
        if len(attachments) > MAX_ATTACHMENTS:
            raise PayloadError(f"too many attachments: {len(attachments)}")
        sticker = _optional(dm, "sticker", dict)
        if _optional(dm, "viewOnce", bool) and (attachments or sticker):
            event.text = f"{event.text}\n{VIEW_ONCE_PLACEHOLDER}".lstrip("\n")
            attachments, sticker = [], None
        download = self.chat_filter is None or self.chat_filter(chat_id)
        if not download:
            log.debug("not downloading media for unknown chat %s", chat_id)
        for data in attachments:
            item = _check("attachments[]", data, dict)
            if download:
                event.attachments.append(await self._download(item))
        if sticker is not None:
            pack_id = _require(sticker, "packId", str)
            sticker_id = _require(sticker, "stickerId", int)
            if download:
                event.attachments.append(
                    await self._download_sticker(pack_id, sticker_id)
                )
        if (poll := _optional(dm, "pollCreate", dict)) is not None:
            event.poll = self._parse_poll(poll)
        contacts = _optional(dm, "contacts", list)
        if contacts:
            event.contact = self._parse_contact(_check("contacts[]", contacts[0], dict))
            if len(contacts) > 1:
                log.warning(
                    "only the first of %d shared contacts is forwarded", len(contacts)
                )
        if not (event.text or event.attachments or event.poll or event.contact):
            log.debug(
                "ignoring data message without content from %s",
                safe_event_id(sender.user_id),
            )
            return None
        return event

    def _expires_in(self, dm: dict) -> int | None:
        """Return the disappearing message timer in seconds, None if unset."""
        value = _optional(dm, "expiresInSeconds", int)
        if value is None or value == 0:
            return None
        if value < 0:
            raise PayloadError(f"invalid expiresInSeconds {value}")
        return min(value, MAX_EXPIRES_IN)

    def _parse_text(self, dm: dict) -> tuple[str, list[TextStyle], list[Mention]]:
        """Return text, styles and mentions with mention placeholders replaced."""
        text = _optional(dm, "message", str) or ""
        length = utf16_len(text)
        if length > MAX_TEXT_LENGTH:
            raise PayloadError(f"text too long: {length} UTF-16 code units")
        styles = []
        for item in self._ranges(dm, "textStyles", length):
            style = _require(item, "style", str)
            kind = SIGNAL_STYLE_NAMES.get(style)  # unknown styles are skipped
            if kind is None:
                log.debug("ignoring unknown Signal text style %s", style)
                continue
            styles.append(TextStyle(item["start"], item["length"], kind))
        found = []
        for item in self._ranges(dm, "mentions", length):
            user_id = self._author(
                _optional(item, "number", str), _optional(item, "uuid", str)
            )
            # names are only known for users who wrote since the start
            name = self._names.get(user_id) or neutral_name(user_id)
            found.append(
                Mention(
                    item["start"],
                    item["length"],
                    Sender(Platform.SIGNAL, user_id, name),
                )
            )
        mentions: list[Mention] = []
        try:
            for raw in reversed(normalize_mentions(text, found)):
                placeholder = f"@{raw.user.display_name}"
                start = raw.start
                text, styles, mentions = splice_text(
                    text, styles, mentions, start, start + raw.length, placeholder
                )
                mentions.insert(0, Mention(start, utf16_len(placeholder), raw.user))
            # placeholders without a (valid) mention
            for index in reversed(
                [i for i, c in enumerate(text) if c == MENTION_PLACEHOLDER]
            ):
                start = utf16_len(text[:index])
                text, styles, mentions = splice_text(
                    text, styles, mentions, start, start + 1, UNKNOWN_MENTION
                )
        except ValueError as e:
            raise PayloadError(f"invalid mention range: {e}") from e
        return text, styles, mentions

    def _ranges(self, dm: dict, key: str, text_length: int) -> list[dict]:
        """Return validated range items (start, length within the text)."""
        items = _optional(dm, key, list) or []
        if len(items) > MAX_RANGES:
            raise PayloadError(f"too many {key}: {len(items)}")
        result = []
        for item in items:
            _check(f"{key}[]", item, dict)
            start = _require(item, "start", int)
            length = _require(item, "length", int)
            if start < 0 or length <= 0 or start + length > text_length:
                raise PayloadError(f"{key} range {start}+{length} outside of text")
            result.append(item)
        return result

    def _parse_poll(self, poll: dict) -> Poll:
        """Parse a pollCreate."""
        question = _require(poll, "question", str)
        options = _require(poll, "options", list)
        if len(options) > MAX_POLL_OPTIONS:
            raise PayloadError(f"too many poll options: {len(options)}")
        return Poll(
            question=_clip(question, MAX_TEXT_LENGTH),
            options=tuple(
                _clip(_check("options[]", o, str), MAX_TEXT_LENGTH) for o in options
            ),
            multiple_answers=bool(_optional(poll, "allowMultiple", bool)),
        )

    def _parse_contact(self, contact: dict) -> Contact:
        """Parse a shared contact."""
        name_data = _optional(contact, "name", dict) or {}
        parts = [
            _optional(name_data, key, str)
            for key in ("prefix", "given", "middle", "family", "suffix")
        ]
        name = " ".join(p for p in parts if p) or _optional(name_data, "nickname", str)
        phone = None
        for item in _optional(contact, "phone", list) or []:
            phone = _optional(_check("phone[]", item, dict), "value", str)
            if phone:
                break
        organization = _optional(contact, "organization", str)
        return Contact(
            name=_clip(name or organization or phone or "?", MAX_NAME_LENGTH),
            phone_number=_clip(phone, MAX_NAME_LENGTH),
        )

    def _new_file(self, suffix: str) -> tuple[Path, Any]:
        """Create a new private file with a generated name; return path, file."""
        path = self.media_dir / f"signal-{secrets.token_hex(8)}{suffix}"
        f = path.open("xb")
        self._written.append(path)
        path.chmod(0o600)
        return path, f

    def _encoded_data(self, result: Any, what: str) -> str | None:
        """Return the base64 data of a `{"data": ...}` result, None if too big."""
        if not isinstance(result, dict) or not isinstance(result.get("data"), str):
            raise PayloadError(f"invalid {what} data")
        encoded = result["data"]
        if len(encoded) > (self.max_download_size + 2) // 3 * 4:
            log.warning("%s larger than the size limit; discarded", what)
            return None
        return encoded

    def _decode_to_file(self, encoded: str, suffix: str, what: str) -> Path:
        """Decode base64 data chunk by chunk into a new file."""
        path, f = self._new_file(suffix)
        with f:
            for pos in range(0, len(encoded), BASE64_CHUNK):
                try:
                    f.write(
                        base64.b64decode(
                            encoded[pos : pos + BASE64_CHUNK], validate=True
                        )
                    )
                except binascii.Error as e:
                    raise PayloadError(f"invalid base64 {what} data") from e
        return path

    async def _download(self, item: dict) -> Attachment:
        """Download one attachment; path is None if too large or unavailable."""
        att_id = _require(item, "id", str)
        content_type = _valid_content_type(_optional(item, "contentType", str))
        size = _optional(item, "size", int)
        attachment = Attachment(
            kind=attachment_kind(
                content_type, bool(_optional(item, "isVoiceNote", bool))
            ),
            path=None,
            filename=safe_filename(_optional(item, "filename", str)),
            content_type=content_type,
            size=size,
            width=_optional(item, "width", int),
            height=_optional(item, "height", int),
        )
        if size is not None and size > self.max_download_size:
            log.info("attachment too large (%d bytes), not downloaded", size)
            return attachment
        try:
            result = await self.client.call("getAttachment", id=att_id)
        except (TransientError, SignalRpcError) as e:
            log.warning("downloading an attachment failed: %s", e)
            return attachment
        encoded = self._encoded_data(result, "attachment")
        if encoded is None:
            return attachment
        suffix = _disk_suffix(content_type, attachment.filename)
        path = self._decode_to_file(encoded, suffix, "attachment")
        attachment.path = path
        attachment.size = path.stat().st_size
        return attachment

    async def _download_sticker(self, pack_id: str, sticker_id: int) -> Attachment:
        """Download a sticker image; path is None for unsupported formats."""
        attachment = Attachment(
            kind=AttachmentKind.STICKER, path=None, filename="sticker"
        )
        try:
            result = await self.client.call(
                "getSticker", packId=pack_id, stickerId=sticker_id
            )
        except (TransientError, SignalRpcError) as e:
            log.warning("downloading a sticker failed: %s", e)
            return attachment
        encoded = self._encoded_data(result, "sticker")
        if encoded is None:
            return attachment
        try:
            data = base64.b64decode(encoded, validate=True)
        except binascii.Error as e:
            raise PayloadError("invalid base64 sticker data") from e
        content_type = sticker_type(data)
        if content_type is None:
            log.info("sticker has an unsupported format")
            return attachment
        suffix = _disk_suffix(content_type, None)
        path, f = self._new_file(suffix)
        with f:
            f.write(data)
        attachment.filename = f"sticker{suffix}"
        attachment.content_type = content_type
        attachment.size = len(data)
        attachment.path = path
        return attachment

    ### Outgoing

    def _text_params(self, message: OutgoingMessage) -> dict[str, Any]:
        """Map text, styles and mentions to send params."""
        styles = []
        for style in message.styles:
            kind = SIGNAL_DOWNGRADES.get(style.kind, style.kind)
            if kind not in SIGNAL_STYLES:
                log.debug("dropping style %s not supported by Signal", style.kind)
                continue
            styles.append(f"{style.start}:{style.length}:{STYLE_KIND_NAMES[kind]}")
        # identical ranges after downgrading would only duplicate styles
        styles = list(dict.fromkeys(styles))
        mentions = [
            f"{m.start}:{m.length}:{m.user.user_id}"
            for m in message.mentions
            if m.user.platform is Platform.SIGNAL
        ]
        return {
            "message": message.text,
            "textStyles": styles or None,
            "mentions": mentions or None,
        }

    def _attachment_uri(self, attachment: Attachment) -> str | None:
        """Encode a local file as data URI, None if it has no file."""
        if attachment.path is None:
            log.warning("skipping attachment %s without file", attachment.filename)
            return None
        filename = safe_filename(attachment.filename or attachment.path.name) or "file"
        content_type = _valid_content_type(attachment.content_type)
        if content_type is None:
            content_type = (
                mimetypes.guess_type(filename)[0] or "application/octet-stream"
            )
        try:
            data = attachment.path.read_bytes()
        except OSError as e:
            raise PermanentError(
                f"cannot read attachment {attachment.path}: {e}"
            ) from e
        encoded = base64.b64encode(data).decode("ascii")
        return f"data:{content_type};filename={filename};base64,{encoded}"

    def send_timeout(self, attachment_bytes: int) -> float:
        """Return the timeout for a send with `attachment_bytes` of files."""
        timeout = self.send_timeout_base + self.send_timeout_per_mb * (
            attachment_bytes / MB
        )
        return min(timeout, self.send_timeout_max)

    async def _send_call(
        self, method: str, attachment_bytes: int = 0, **params: Any
    ) -> dict:
        """Run a rate limited sending call and check its result."""
        async with self._limiter:
            try:
                result = await self.client.call(
                    method, rpc_timeout=self.send_timeout(attachment_bytes), **params
                )
            except SignalRpcTimeout as e:
                log.warning(
                    "%s timed out; it may have been sent already, so the retry "
                    "may duplicate it",
                    method,
                )
                raise TransientError(str(e)) from e
            except SignalRpcError as e:
                if GROUP_ERROR_PATTERNS.search(str(e)):
                    raise PermanentError(f"chat unavailable: {e}") from e
                raise
        if not isinstance(result, dict):
            raise PermanentError(f"invalid {method} result: {safe_text(result)}")
        self._check_results(method, result)
        return result

    def _check_results(self, method: str, result: dict) -> None:
        """Raise if a group send failed for every recipient."""
        results = result.get("results")  # absent for some result types
        if not isinstance(results, list) or not results:
            return
        types = [r.get("type") if isinstance(r, dict) else None for r in results]
        failed = [t for t in types if t != "SUCCESS"]
        if not failed:
            return
        if len(failed) < len(types):
            log.warning(
                "%s failed for %d of %d recipients: %s",
                method,
                len(failed),
                len(types),
                sorted(set(failed)),
            )
            return
        transient = classify_send_results(method, results)
        if transient is not None:
            raise transient
        raise PermanentError(
            f"{method} failed for all recipients: {sorted(set(failed))}"
        )

    def _quote_params(
        self, reply_to: MessageRef | None, quote_text: str | None = None
    ) -> dict[str, Any]:
        """Map a reply target to quote params.

        Signal apps show the quoted text sent along with the reply, so a
        reply without it shows an empty quote; `quote_text` fills it in.
        """
        if reply_to is None:
            return {}
        timestamp = _ref_timestamp(reply_to)
        if not reply_to.author:
            raise PermanentError(f"reply target without author: {_ref_text(reply_to)}")
        params: dict[str, Any] = {
            "quoteTimestamp": timestamp,
            "quoteAuthor": reply_to.author,
        }
        if quote_text:
            params["quoteMessage"] = quote_text
        return params

    async def send_message(
        self, chat_id: str, message: OutgoingMessage
    ) -> list[MessageRef]:
        """Send a message to a group; returns a single ref.

        Long texts need no splitting: signal-cli sends them as long-text
        attachment automatically.
        """
        attachments = [
            uri for a in message.attachments if (uri := self._attachment_uri(a))
        ]
        result = await self._send_call(
            "send",
            attachment_bytes=sum(len(uri) * 3 // 4 for uri in attachments),
            groupId=chat_id,
            **self._text_params(message),
            attachments=attachments or None,
            **self._quote_params(message.reply_to, message.quote_text),
        )
        timestamp = result.get("timestamp")  # validated right below
        if not isinstance(timestamp, int) or isinstance(timestamp, bool):
            raise PermanentError(f"send result without timestamp: {safe_text(result)}")
        return [MessageRef(Platform.SIGNAL, chat_id, str(timestamp), self.account)]

    def _own_target(self, target: MessageRef) -> int:
        """Check that `target` was sent by the bridge; return its timestamp."""
        timestamp = _ref_timestamp(target)
        if target.author is not None and target.author != self.account:
            raise PermanentError(
                f"cannot change message of another user: {_ref_text(target)}"
            )
        return timestamp

    async def edit_message(self, target: MessageRef, message: OutgoingMessage) -> None:
        """Edit a message sent by the bridge (text, styles and mentions)."""
        timestamp = self._own_target(target)
        await self._send_call(
            "send",
            groupId=target.chat_id,
            editTimestamp=timestamp,
            **self._text_params(message),
        )

    async def delete_message(self, target: MessageRef) -> None:
        """Delete a message sent by the bridge for everyone."""
        timestamp = self._own_target(target)
        await self._send_call(
            "remoteDelete", groupId=target.chat_id, targetTimestamp=timestamp
        )

    async def send_reaction(
        self,
        target: MessageRef,
        emoji: str,
        remove: bool = False,
        *,
        sender_id: str | None = None,
    ) -> bool:
        """Set or remove a reaction on behalf of `sender_id`.

        Signal supports any emoji, but the bridge account can hold only
        one reaction per message. The first sender gets the native
        reaction (and may change it); reactions of other senders return
        False, so that the core emulates them. Removals only touch the
        native reaction of the same sender, else False is returned.

        The slot owners are kept in memory only: after a restart, removing
        an earlier native reaction returns False.
        """
        timestamp = _ref_timestamp(target)
        if not target.author:
            raise PermanentError(f"reaction target without author: {_ref_text(target)}")
        key = (target.chat_id, target.message_id, target.author)
        holder = self._reactions.get(key)  # None: slot is free
        if remove:
            if holder is None or holder[0] != sender_id:
                return False
            emoji = holder[1]
        elif holder is not None and holder[0] != sender_id:
            return False
        await self._send_call(
            "sendReaction",
            groupId=target.chat_id,
            emoji=emoji,
            targetAuthor=target.author,
            targetTimestamp=timestamp,
            remove=remove,
        )
        if remove:
            del self._reactions[key]
        else:
            self._reactions.pop(key, None)  # re-insert as newest entry
            self._reactions[key] = (sender_id, emoji)
            if len(self._reactions) > MAX_TRACKED_REACTIONS:
                # forget the oldest entry (insertion order)
                del self._reactions[next(iter(self._reactions))]
        return True

    ### Health and helpers

    async def health(self) -> HealthStatus:
        """Check the daemon connection, account, subscription and handling."""
        failures = self.client.handler_failures
        if failures >= MAX_HANDLER_FAILURES:
            return HealthStatus(
                Platform.SIGNAL,
                False,
                f"handling Signal messages failed {failures} times in a row",
            )
        if self._receiving and self.client.connected and not self.client.subscribed:
            return HealthStatus(
                Platform.SIGNAL, False, "not subscribed to Signal messages"
            )
        try:
            client = await self._connected_client()
            version = await client.call("version")
            accounts = await client.call("listAccounts")
        except (TransientError, PermanentError) as e:
            return HealthStatus(Platform.SIGNAL, False, f"signal-cli unavailable: {e}")
        version_text = version.get("version") if isinstance(version, dict) else None
        if not isinstance(accounts, list):
            return HealthStatus(Platform.SIGNAL, False, "invalid listAccounts result")
        numbers = [a.get("number") for a in accounts if isinstance(a, dict)]
        if self.account not in numbers:
            return HealthStatus(
                Platform.SIGNAL,
                False,
                f"account {safe_event_id(self.account)} not registered in "
                f"signal-cli {version_text}",
            )
        return HealthStatus(Platform.SIGNAL, True, f"signal-cli {version_text}")

    async def chat_available(self, chat_id: str) -> bool:
        """Check whether the bridge account can post to group `chat_id`.

        True if the group exists, is not blocked or terminated, the account
        is a member and allowed to send (`permissionSendMessage` is
        `ONLY_ADMINS` -> must be admin). False otherwise, also if the
        account is not registered in signal-cli. Connection problems raise
        `TransientError`.
        """
        client = await self._connected_client()
        try:
            groups = await client.call("listGroups")
        except SignalRpcError as e:
            log.warning("cannot list Signal groups (account registered?): %s", e)
            return False
        if not isinstance(groups, list):
            raise PermanentError(f"invalid listGroups result: {safe_text(groups)}")
        for group in groups:
            if isinstance(group, dict) and group.get("id") == chat_id:
                return self._can_post(group)
        log.info("Signal group %s not found", chat_id)
        return False

    def _can_post(self, group: dict) -> bool:
        """Return True if the account may post to the listGroups `group`."""
        # flags are optional in older signal-cli versions; missing -> default
        if group.get("isMember") is not True:
            log.info("not a member of Signal group %s", group["id"])
            return False
        if group.get("isBlocked") is True or group.get("isTerminated") is True:
            log.info("Signal group %s is blocked or terminated", group["id"])
            return False
        if group.get("permissionSendMessage") == "ONLY_ADMINS":
            admin = any(
                isinstance(m, dict)
                and m.get("isAdmin") is True
                and self._is_own(m.get("number"), m.get("uuid"))
                for m in group.get("members") or []
            )
            if not admin:
                log.info("only admins may post to Signal group %s", group["id"])
                return False
        return True

    async def list_groups(self) -> list[dict]:
        """List the groups of the account: id, name and member numbers/UUIDs."""
        client = await self._connected_client()
        groups = []
        for group in await client.call("listGroups"):
            if not isinstance(group, dict) or not isinstance(group.get("id"), str):
                log.warning("skipping invalid group entry %s", safe_text(group))
                continue
            members = [
                m.get("number") or m.get("uuid")
                for m in group.get("members") or []
                if isinstance(m, dict)
            ]
            groups.append(
                {"id": group["id"], "name": group.get("name") or "", "members": members}
            )
        return groups

    async def register(
        self, number: str, captcha: str | None = None, voice: bool = False
    ) -> None:
        """Start registering `number` (SMS or voice verification)."""
        client = await self._connected_client()
        await client.call("register", account=number, captcha=captcha, voice=voice)

    async def verify(self, number: str, code: str, pin: str | None = None) -> None:
        """Finish registering `number` with the received verification code."""
        client = await self._connected_client()
        await client.call(
            "verify",
            account=number,
            verificationCode=code.replace("-", "").strip(),
            pin=pin,
        )
