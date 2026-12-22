"""Bridge configuration: TOML file with group pairs and global options.

The config file is read with `tomllib` and validated with pydantic models.
Unknown keys are rejected, so that typos do not go unnoticed. The helper
CLI edits the file via `ConfigFile`, which uses `tomlkit` to keep comments
and formatting intact.

Secrets (the Telegram bot token) do not live in the config file but come
from environment variables.
"""

import base64
import binascii
import contextlib
import errno
import fcntl
import logging
import os
import tempfile
import time
import tomllib
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Annotated, Self

import tomlkit
from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    StrictFloat,
    StrictInt,
    ValidationError,
    field_validator,
    model_validator,
)
from tomlkit.container import Container
from tomlkit.exceptions import ParseError
from tomlkit.items import AoT, Comment, Item, Null, Table, Whitespace
from tomlkit.toml_document import TOMLDocument

from .model import ConfigError, ContentType, Platform

log = logging.getLogger(__name__)

#: Environment variable holding the config file path
CONFIG_PATH_ENV = "TGSB_CONFIG"
DEFAULT_CONFIG_PATH = Path("/config/bridge.toml")

#: Environment variable holding the Telegram bot token
TELEGRAM_TOKEN_ENV = "TELEGRAM_BOT_TOKEN"

#: File mode for written config files (may reference private chat IDs)
CONFIG_FILE_MODE = 0o600

# Reusable field types
PositiveInt = Annotated[StrictInt, Field(gt=0)]
PairName = Annotated[str, Field(pattern=r"^[A-Za-z0-9_.-]{1,64}$")]


def _normalize_base64(value: str) -> str:
    """Return the base64 string `value` with normalized padding.

    Missing padding is added (Signal always uses padded IDs); wrong
    padding or undecodable values raise `ValueError`.
    """
    stripped = value.rstrip("=")
    padding = -len(stripped) % 4
    given = len(value) - len(stripped)
    if padding == 3 or (given and given != padding):
        raise ValueError("invalid base64 padding")
    normalized = stripped + "=" * padding
    try:
        base64.b64decode(normalized, validate=True)
    except binascii.Error as error:
        raise ValueError(f"invalid base64: {error}") from None
    return normalized


# Signal group IDs are base64 encoded
SignalGroupId = Annotated[
    str,
    Field(min_length=2, pattern=r"^[A-Za-z0-9+/]+={0,2}$"),
    AfterValidator(_normalize_base64),
]
# Signal accounts are phone numbers in E.164 format
PhoneNumber = Annotated[str, Field(pattern=r"^\+[1-9][0-9]{6,14}$")]


class _Model(BaseModel):
    """Base model: unknown keys are errors, assignments are validated."""

    model_config = ConfigDict(extra="forbid", validate_assignment=True)


### Settings sections


class BridgeSettings(_Model):
    """Global bridge options (`[bridge]` section)."""

    # SQLite database file
    database: Path = Path("/data/bridge.sqlite3")
    # Days after which message map entries expire (2 to 3650)
    retention_days: Annotated[StrictInt, Field(ge=2, le=3650)] = 30
    # Directory for temporary media downloads
    media_dir: Path = Path("/data/media")
    # Largest media file the bridge downloads, in MB
    max_media_size_mb: PositiveInt = 100
    # Minutes after which retries of a failing event give up; the event is
    # then logged as failed and skipped. Keep this well below Telegram's
    # ~24 h retention of unconfirmed updates.
    retry_horizon_minutes: Annotated[StrictInt, Field(ge=1, le=720)] = 60


class TelegramSettings(_Model):
    """Telegram options (`[telegram]` section); the token comes from env."""

    # Seconds to wait for further album (media group) parts
    album_delay: Annotated[StrictFloat, Field(ge=0, le=60)] = 1.5


class SignalSettings(_Model):
    """Signal options (`[signal]` section)."""

    # Phone number of the bridge's Signal account
    account: PhoneNumber
    # Host and port of the signal-cli JSON-RPC daemon
    rpc_host: Annotated[str, Field(min_length=1)] = "signal-cli"
    rpc_port: Annotated[StrictInt, Field(ge=1, le=65535)] = 7583
    # Largest attachment sent to or received from Signal, in MB; the
    # whole file passes through memory base64 encoded, also in the
    # signal-cli JVM, whose heap is limited, so the value is capped at 50
    max_attachment_size_mb: Annotated[StrictInt, Field(gt=0, le=50)] = 25


class ForwardConfig(_Model):
    """Content types to forward for a pair; one flag per `ContentType`."""

    text: StrictBool = True
    media: StrictBool = True
    stickers: StrictBool = True
    reactions: StrictBool = True
    edits: StrictBool = True
    deletions: StrictBool = True
    polls: StrictBool = True
    locations: StrictBool = True
    contacts: StrictBool = True


class PairConfig(_Model):
    """One bridged group pair (`[[pairs]]` entry)."""

    name: PairName
    telegram_chat_id: StrictInt
    signal_group_id: SignalGroupId
    enabled: StrictBool = True
    forward: ForwardConfig = Field(default_factory=ForwardConfig)

    @field_validator("telegram_chat_id")
    @classmethod
    def _check_chat_id(cls, value: int) -> int:
        """Reject non-group chat IDs; Telegram group IDs are negative."""
        if value >= 0:
            raise ValueError("must be negative (Telegram group chat IDs are)")
        return value

    def enabled_types(self) -> set[ContentType]:
        """Return the content types which get forwarded for this pair."""
        return {ct for ct in ContentType if getattr(self.forward, ct.value)}

    def chat_id(self, platform: Platform) -> str:
        """Return the chat ID of this pair on `platform` as string."""
        if platform is Platform.TELEGRAM:
            return str(self.telegram_chat_id)
        return self.signal_group_id


class Config(_Model):
    """The complete bridge configuration."""

    bridge: BridgeSettings = Field(default_factory=BridgeSettings)
    telegram: TelegramSettings = Field(default_factory=TelegramSettings)
    signal: SignalSettings
    pairs: list[PairConfig] = Field(default_factory=list)

    @model_validator(mode="after")
    def _check_pairs(self) -> Self:
        """Run the pair consistency checks during validation."""
        problems = self._pair_problems()
        if problems:
            raise ValueError("; ".join(problems))
        return self

    def _pair_problems(self) -> list[str]:
        """Return a list of pair consistency problems (empty if fine)."""
        problems = []
        names: set[str] = set()
        tg_chats: set[int] = set()
        signal_groups: set[str] = set()
        for pair in self.pairs:
            if pair.name in names:
                problems.append(f"duplicate pair name {pair.name!r}")
            if pair.telegram_chat_id in tg_chats:
                problems.append(
                    f"Telegram chat {pair.telegram_chat_id} used by several pairs"
                )
            if pair.signal_group_id in signal_groups:
                problems.append(
                    f"Signal group {pair.signal_group_id} used by several pairs"
                )
            names.add(pair.name)
            tg_chats.add(pair.telegram_chat_id)
            signal_groups.add(pair.signal_group_id)
        return problems

    def validate_pairs(self) -> None:
        """Check that pair names are unique and no chat is used twice.

        Raises `ConfigError` listing all problems found.
        """
        problems = self._pair_problems()
        if problems:
            raise ConfigError("invalid pairs: " + "; ".join(problems))

    def pair_for(self, platform: Platform, chat_id: str) -> PairConfig | None:
        """Return the enabled pair using `chat_id` on `platform`, if any."""
        for pair in self.pairs:
            if pair.enabled and pair.chat_id(platform) == chat_id:
                return pair
        return None


### Loading


def _format_validation_error(source: Path | str, error: ValidationError) -> str:
    """Return a readable, multi-line message for a pydantic error."""
    lines = [f"invalid config {source}:"]
    for item in error.errors():
        parts: list[str] = []
        for loc in item["loc"]:
            if isinstance(loc, int):
                parts.append(f"[{loc}]")
            else:
                parts.append(f".{loc}" if parts else str(loc))
        location = "".join(parts) or "(top level)"
        lines.append(f"  {location}: {item['msg']}")
    return "\n".join(lines)


def _validate(source: Path | str, data: dict) -> Config:
    """Validate `data` as `Config`, raising `ConfigError` on problems."""
    try:
        return Config.model_validate(data)
    except ValidationError as error:
        raise ConfigError(_format_validation_error(source, error)) from None


def _read_text(path: Path) -> str:
    """Read the config file text, raising `ConfigError` on problems."""
    try:
        return path.read_text(encoding="utf-8")
    except FileNotFoundError:
        raise ConfigError(f"config file not found: {path}") from None
    except (OSError, UnicodeDecodeError) as error:
        raise ConfigError(f"cannot read config file {path}: {error}") from None


def load_config(path: Path) -> Config:
    """Load and validate the config file at `path`.

    Raises `ConfigError` with a readable message if the file is missing,
    is not valid TOML or does not match the schema.
    """
    path = Path(path)
    text = _read_text(path)
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError as error:
        raise ConfigError(f"invalid TOML in {path}: {error}") from None
    return _validate(path, data)


def default_config_path() -> Path:
    """Return the config path from `TGSB_CONFIG` or the default path."""
    value = os.environ.get(CONFIG_PATH_ENV, "").strip()
    return Path(value) if value else DEFAULT_CONFIG_PATH


def telegram_token() -> str:
    """Return the bot token from `TELEGRAM_BOT_TOKEN`.

    Raises `ConfigError` if the variable is missing or empty.
    """
    token = os.environ.get(TELEGRAM_TOKEN_ENV, "").strip()
    if not token:
        raise ConfigError(f"environment variable {TELEGRAM_TOKEN_ENV} is not set")
    return token


### Writing


def _fsync_dir(directory: Path) -> None:
    """Flush the directory entry changes of `directory` to disk."""
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _write_in_place(path: Path, text: str) -> None:
    """Overwrite `path` in place (not atomic) with mode `CONFIG_FILE_MODE`."""
    with open(path, "w", encoding="utf-8") as file:
        file.write(text)
        file.flush()
        os.fsync(file.fileno())
    os.chmod(path, CONFIG_FILE_MODE)


def _atomic_write(path: Path, text: str) -> None:
    """Write `text` to `path` atomically with mode `CONFIG_FILE_MODE`.

    The data goes to a temp file in the same directory first, which then
    replaces the target, so readers never see a partially written file.

    - symlinks are followed, so the link stays and its target gets updated
    - when running as root, the owner and group of an existing file are kept
    - if the file cannot be replaced because it is a bind-mounted single
      file (EBUSY), it is overwritten in place instead, with a warning
    """
    target = Path(os.path.realpath(path))
    original = target.stat() if target.exists() else None
    fd, tmp_name = tempfile.mkstemp(
        dir=target.parent, prefix=f".{target.name}.", suffix=".tmp"
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as file:
            file.write(text)
            file.flush()
            os.fsync(file.fileno())
        os.chmod(tmp_path, CONFIG_FILE_MODE)
        if original is not None and os.geteuid() == 0:
            os.chown(tmp_path, original.st_uid, original.st_gid)
        try:
            os.replace(tmp_path, target)
        except OSError as error:
            if error.errno != errno.EBUSY:
                raise
            log.warning(
                "Cannot replace %s (bind-mounted file?), writing it in place",
                target,
            )
            _write_in_place(target, text)
            tmp_path.unlink()
            return
        _fsync_dir(target.parent)
    except BaseException:
        # Remove the temp file, then let the error propagate
        tmp_path.unlink(missing_ok=True)
        raise


def write_example_config(path: Path, *, overwrite: bool = False) -> None:
    """Write `EXAMPLE_CONFIG` to `path`.

    Raises `ConfigError` if the file exists and `overwrite` is false.
    """
    path = Path(path)
    if path.exists() and not overwrite:
        raise ConfigError(f"config file already exists: {path}")
    _atomic_write(path, EXAMPLE_CONFIG)


class ConfigFile:
    """Comment preserving editor for the config file.

    Call `load()` first. All edits are validated before they are applied
    to the document, so the document always holds a valid config. Changes
    are only written to disk by `save()`.
    """

    # Path of the config file
    path: Path
    # Parsed tomlkit document; None until `load()` was called
    document: TOMLDocument | None = None
    # Validated config matching `document`; None until `load()` was called
    _config: Config | None = None
    # True if the document was changed since `locked()` loaded it
    _dirty: bool = False

    def __init__(self, path: Path) -> None:
        """Create an editor for the config file at `path`."""
        self.path = Path(path)

    def load(self) -> Config:
        """Read and validate the file; return the validated config."""
        text = _read_text(self.path)
        try:
            document = tomlkit.parse(text)
        except ParseError as error:
            raise ConfigError(f"invalid TOML in {self.path}: {error}") from None
        self._config = _validate(self.path, document.unwrap())
        self.document = document
        return self._config

    def _require_document(self) -> TOMLDocument:
        """Return the loaded document or raise `ConfigError`."""
        if self.document is None:
            raise ConfigError(f"config file {self.path} not loaded; call load()")
        return self.document

    @property
    def config(self) -> Config:
        """The validated config matching the current document."""
        self._require_document()
        if self._config is None:
            raise ConfigError(f"config file {self.path} not loaded; call load()")
        return self._config

    def _apply(self, document: TOMLDocument) -> None:
        """Validate the edited `document` and make it the current one."""
        self._config = _validate(self.path, document.unwrap())
        self.document = document
        self._dirty = True

    def _edit_copy(self) -> TOMLDocument:
        """Return an independent copy of the current document for editing."""
        return tomlkit.parse(tomlkit.dumps(self._require_document()))

    def _pairs(self, document: TOMLDocument) -> AoT:
        """Return the `pairs` array of tables, creating it if needed."""
        if "pairs" not in document:
            document.append("pairs", tomlkit.aot())
        pairs = document["pairs"]
        if isinstance(pairs, list) and not isinstance(pairs, AoT) and not pairs:
            # An empty inline array (`pairs = []`) cannot hold tables
            document.remove("pairs")
            document.append("pairs", tomlkit.aot())
            pairs = document["pairs"]
        if not isinstance(pairs, AoT):
            raise ConfigError(f"'pairs' in {self.path} is not an array of tables")
        return pairs

    def add_pair(self, pair: PairConfig) -> None:
        """Add `pair`; raises `ConfigError` if it conflicts with others."""
        document = self._edit_copy()
        table = tomlkit.table()
        table.add("name", pair.name)
        table.add("telegram_chat_id", pair.telegram_chat_id)
        table.add("signal_group_id", pair.signal_group_id)
        table.add("enabled", pair.enabled)
        # Only write flags which differ from the defaults
        changed = pair.forward.model_dump(exclude_defaults=True)
        if changed:
            forward: Table = tomlkit.table()
            for key, value in changed.items():
                forward.add(key, value)
            table.add("forward", forward)
        self._pairs(document).append(table)
        self._apply(document)

    def remove_pair(self, name: str) -> None:
        """Remove the pair called `name`; `ConfigError` if unknown."""
        document = self._edit_copy()
        pairs = self._pairs(document)
        names = [table["name"] for table in pairs]
        if name not in names:
            raise ConfigError(f"unknown pair {name!r}")
        index = names.index(name)
        table = pairs[index]
        previous = pairs[index - 1] if index > 0 else _item_before(document, "pairs")
        _move_comments(table, previous)
        del pairs[index]
        if not pairs:
            # An empty array of tables would be written as `pairs = []`
            document.remove("pairs")
        self._apply(document)

    def _pair_table(self, document: TOMLDocument, name: str) -> Table:
        """Return the table of the pair called `name`; `ConfigError` if unknown."""
        for table in self._pairs(document):
            if table["name"] == name:
                return table
        raise ConfigError(f"unknown pair {name!r}")

    def set_pair_forward(self, name: str, flags: dict[ContentType | str, bool]) -> bool:
        """Change content switches of the pair called `name`.

        Flags set to their default (True) are removed from the file, others
        are written; an empty `forward` table is removed. Returns True if
        anything changed. Raises `ConfigError` for unknown pairs or
        content types.
        """
        valid = {str(ct) for ct in ContentType}
        unknown = sorted(str(key) for key in flags if str(key) not in valid)
        if unknown:
            raise ConfigError(f"unknown content type(s): {', '.join(unknown)}")
        document = self._edit_copy()
        table = self._pair_table(document, name)
        current = self.config.pairs[
            [pair.name for pair in self.config.pairs].index(name)
        ].forward
        if all(getattr(current, str(key)) == value for key, value in flags.items()):
            return False
        if "forward" not in table:
            table.add("forward", tomlkit.table())
        forward = table["forward"]
        for key, value in flags.items():
            key = str(key)
            if value:
                if key in forward:
                    del forward[key]
            else:
                forward[key] = False
        if not forward:
            del table["forward"]
        self._apply(document)
        return True

    def set_signal_account(self, number: str) -> bool:
        """Set the Signal account number; returns True if it changed.

        Raises `ConfigError` if the number is not in E.164 format.
        """
        if self.config.signal.account == number:
            return False
        document = self._edit_copy()
        document["signal"]["account"] = number
        self._apply(document)
        return True

    def set_pair_enabled(self, name: str, enabled: bool) -> bool:
        """Enable or disable the pair called `name`.

        Returns True if the flag changed; raises `ConfigError` if the pair
        is unknown.
        """
        document = self._edit_copy()
        for table in self._pairs(document):
            if table["name"] == name:
                break
        else:
            raise ConfigError(f"unknown pair {name!r}")
        current = table.get("enabled", True)
        if current == enabled:
            return False
        table["enabled"] = enabled
        self._apply(document)
        return True

    def replace_telegram_chat_id(self, old: int, new: int) -> bool:
        """Replace Telegram chat ID `old` by `new` (group migration).

        Returns True if a pair was changed.
        """
        document = self._edit_copy()
        changed = False
        for table in self._pairs(document):
            if table["telegram_chat_id"] == old:
                table["telegram_chat_id"] = new
                changed = True
        if changed:
            self._apply(document)
        return changed

    @contextlib.contextmanager
    def locked(
        self,
        *,
        timeout: float | None = None,
        on_wait: Callable[[], None] | None = None,
        wait_notice: float = 1.0,
    ) -> Iterator[Config]:
        """Edit the file under an exclusive lock; yields the fresh config.

        Takes an exclusive `flock` on the sidecar file `<config>.lock` next
        to the resolved config path (opened without following symlinks,
        mode 0o600), re-reads the document from disk, so that changes by
        other writers are not lost, and saves the document on a clean exit
        if it was changed. The lock is released on exit.

        Without `timeout`, waits for the lock as long as needed. With
        `timeout` (seconds), raises `ConfigError` if the lock cannot be
        taken in time; `on_wait` is then called once after `wait_notice`
        seconds of waiting (e.g. to tell the user).
        """
        resolved = self.path.resolve()
        lock_path = resolved.with_name(f"{resolved.name}.lock")
        try:
            fd = os.open(
                lock_path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, CONFIG_FILE_MODE
            )
        except OSError as error:
            raise ConfigError(f"cannot open lock file {lock_path}: {error}") from None
        try:
            os.fchmod(fd, CONFIG_FILE_MODE)
            _flock(fd, timeout, resolved, on_wait, wait_notice)
            config = self.load()
            self._dirty = False
            yield config
            if self._dirty:
                self.save()
        finally:
            # Closing the descriptor releases the lock
            os.close(fd)

    def save(self) -> None:
        """Write the document back to disk (atomic, mode 0o600)."""
        document = self._require_document()
        _atomic_write(self.path, tomlkit.dumps(document))


### Locking


def _flock(
    fd: int,
    timeout: float | None,
    path: Path,
    on_wait: Callable[[], None] | None = None,
    wait_notice: float = 1.0,
) -> None:
    """Take an exclusive lock on `fd`, waiting at most `timeout` seconds.

    `on_wait` is called once after `wait_notice` seconds of waiting.
    """
    if timeout is None:
        fcntl.flock(fd, fcntl.LOCK_EX)
        return
    start = time.monotonic()
    notified = False
    while True:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return
        except BlockingIOError:
            waited = time.monotonic() - start
            if waited >= timeout:
                raise ConfigError(
                    f"config file {path} is locked by another process"
                ) from None
            if on_wait is not None and not notified and waited >= wait_notice:
                notified = True
                on_wait()
            time.sleep(0.05)


### Comment handling (best effort)


def _item_before(document: TOMLDocument, key: str) -> Item | None:
    """Return the keyed top level item before `key`, if any."""
    previous = None
    for item_key, item in document.body:
        if item_key is not None and item_key.key == key:
            return previous
        if item_key is not None:
            previous = item
    return None


def _tail(table: Table) -> Container:
    """Return the container whose end is rendered last for `table`.

    Comments in front of the next table header end up at the end of the
    deepest last sub table of the table before it.
    """
    container = table.value
    while True:
        keyed = [item for key, item in container.body if key is not None]
        if not keyed or not isinstance(keyed[-1], Table) or keyed[-1].is_super_table():
            return container
        container = keyed[-1].value


def _move_comments(removed: Table, previous: Item | None) -> None:
    """Keep the comments of neighbors when the table `removed` is deleted.

    Comments directly in front of the removed table (at the end of
    `previous`) belong to it and are dropped. Comments at the end of the
    removed table belong to the next table and are moved to the end of
    `previous`. Does nothing if `previous` is not a table.
    """
    if not isinstance(previous, Table):
        return
    before = _tail(previous).body
    for index in range(len(before) - 1, -1, -1):
        key, item = before[index]
        if isinstance(item, Null):
            continue
        if key is not None or not isinstance(item, Comment):
            break
        before[index] = (None, Null())
    after = _tail(removed).body
    trailing: list[Item] = []
    for key, item in reversed(after):
        if key is not None or not isinstance(item, Comment | Whitespace | Null):
            break
        trailing.insert(0, item)
    target = _tail(previous)
    for item in trailing:
        if not isinstance(item, Null):
            target.append(None, item)


### Example config

EXAMPLE_CONFIG = """\
# tg-signal-bridge configuration
#
# Secrets do not belong into this file: the Telegram bot token is read from
# the TELEGRAM_BOT_TOKEN environment variable.
#
# Unknown keys are reported as errors, so typos do not go unnoticed.

[bridge]
# SQLite database holding the message map, user map and processed events.
# No message content is stored.
database = "/data/bridge.sqlite3"
# Days (2 to 3650) after which message map entries expire. Replies, edits,
# deletions and reactions referring to expired messages cannot be bridged.
retention_days = 30
# Directory for temporary media downloads; files are removed after
# forwarding.
media_dir = "/data/media"
# Largest media file (in MB) the bridge downloads. Larger files are
# replaced by a placeholder message naming the file.
max_media_size_mb = 100
# Minutes after which the bridge stops retrying an event which keeps
# failing (e.g. the other side is down) and skips it. While an event is
# retried, Telegram intake for all pairs waits, so keep this well below
# Telegram's ~24 h retention of unconfirmed updates.
retry_horizon_minutes = 60

[telegram]
# Seconds to wait for further parts of a Telegram album before forwarding
# it as one message.
album_delay = 1.5

[signal]
# Phone number of the dedicated Signal account used by the bridge
# (international format).
account = "+4912345678"
# Host and port of the signal-cli JSON-RPC daemon.
rpc_host = "signal-cli"
rpc_port = 7583
# Largest attachment (in MB) sent to or received from Signal. Files pass
# through memory base64 encoded, so keep this modest.
max_attachment_size_mb = 25

# One [[pairs]] entry per bridged group pair. Use the helper CLI to list
# the available chats and groups with their IDs and to add pairs.
[[pairs]]
# Unique name of the pair (letters, digits, "_", "-" and "." only)
name = "example"
# Telegram chat ID (group IDs are negative, supergroup IDs start with -100)
telegram_chat_id = -1001234567890
# Signal group ID (base64)
signal_group_id = "QUJDREVGR0hJSktMTU5PUFFSU1RVVldYWVowMTIzNDU="
# Set to false to pause bridging for this pair
enabled = true

# Content types to forward in both directions; all default to true.
[pairs.forward]
text = true
media = true
stickers = true
reactions = true
edits = true
# Signal deletions, and the /delete command on Telegram (the Bot API does
# not report normal deletions)
deletions = true
polls = true
locations = true
contacts = true
"""
