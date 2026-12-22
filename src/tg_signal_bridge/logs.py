"""Logging setup for the bridge.

The log level comes from the `TGSB_LOG_LEVEL` environment variable (or an
explicit argument) and can be one of TRACE, DEBUG, INFO, WARNING or ERROR.
TRACE is a custom level below DEBUG for very verbose protocol output.

All log output passes through a redaction step which removes Telegram bot
tokens, so that secrets never end up in logs, e.g. via request URLs logged
by HTTP libraries or in exception tracebacks. It also masks phone numbers
("+" followed by 7-15 digits), keeping the last 2 digits.
"""

import logging
import os
import re
import sys
from types import TracebackType

from .model import ConfigError

#: Custom log level for very verbose output (below DEBUG)
TRACE = 5
logging.addLevelName(TRACE, "TRACE")

#: Environment variable selecting the log level
LOG_LEVEL_ENV = "TGSB_LOG_LEVEL"

#: Environment variable with the command which runs the helper CLI, used in
#: the hints printed and logged for the user (the compose setup sets it to
#: `just tgsb`, so the hints can be copied and pasted on the host)
COMMAND_ENV = "TGSB_COMMAND"

#: Level names accepted by `setup_logging()`
LEVELS: dict[str, int] = {
    "TRACE": TRACE,
    "DEBUG": logging.DEBUG,
    "INFO": logging.INFO,
    "WARNING": logging.WARNING,
    "ERROR": logging.ERROR,
}


def cli_command(args: str) -> str:
    """Return the command line running the helper CLI with `args`, for hints.

    Uses the command from `TGSB_COMMAND` (default: `tgsb`).
    """
    prefix = os.environ.get(COMMAND_ENV, "").strip() or "tgsb"
    return f"{prefix} {args}"


#: Chatty third party loggers which get quieted down
NOISY_LOGGERS = ("httpx", "httpcore", "telegram", "apscheduler", "aiosqlite")

LOG_FORMAT = "%(asctime)s %(levelname)-7s %(name)s: %(message)s"

# Telegram bot tokens look like "<bot id>:<secret>"; the ":" may also be
# URL-encoded as "%3A"
_TOKEN_RE = re.compile(r"\d+(?::|%3[Aa])[A-Za-z0-9_-]{30,}")
_REDACTED = "<redacted-token>"

# Phone numbers in event IDs, e.g. "signal:+4912345678:..."
_PHONE_RE = re.compile(r"\+(\d{3,})")
# Phone numbers in general log output (E.164: up to 15 digits)
_LOG_PHONE_RE = re.compile(r"(?<![\w+])\+(\d{7,15})(?!\d)")

# Formatter used to render tracebacks before redacting them
_EXC_FORMATTER = logging.Formatter()


def _mask_phone(match: re.Match[str]) -> str:
    """Mask all but the last 2 digits of a phone number match."""
    digits = match.group(1)
    return "+" + "*" * (len(digits) - 2) + digits[-2:]


def redact_secrets(text: str) -> str:
    """Return `text` with bot tokens replaced; phone numbers are kept.

    Used for output meant for the operator, e.g. the bridge's own account
    in CLI output. Logs use `redact()`, which also masks phone numbers.
    """
    return _TOKEN_RE.sub(_REDACTED, text)


def redact(text: str) -> str:
    """Return `text` with bot tokens replaced and phone numbers masked."""
    return _LOG_PHONE_RE.sub(_mask_phone, redact_secrets(text))


def safe_event_id(event_id: str) -> str:
    """Return `event_id` with phone numbers masked for logging.

    Only the last 2 digits of each number are kept, e.g.
    "signal:+4912345678:17:msg" becomes "signal:+********78:17:msg".
    """
    return _PHONE_RE.sub(_mask_phone, event_id)


class RedactingFilter(logging.Filter):
    """Filter which removes bot tokens and phone numbers from log records.

    It redacts the message, the cached traceback text and the stack info.
    `setup_logging()` attaches it to its handlers rather than to loggers:
    logger filters only see records logged directly on that logger, not
    the ones propagated up from child loggers, while handler filters see
    every record the handler emits. Since the record is changed in place,
    handlers running after this one see the redacted record as well.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        """Redact `record` in place; never drops records and never raises."""
        try:
            message = record.getMessage()
        except (TypeError, ValueError) as error:
            # Bad format arguments: keep the raw message and the arguments
            # for debugging instead of failing the log call
            message = f"{record.msg} (bad log arguments {record.args!r}: {error})"
        record.msg = redact(message)
        record.args = None
        if record.exc_info and not record.exc_text:
            record.exc_text = _EXC_FORMATTER.formatException(record.exc_info)
        if record.exc_text:
            record.exc_text = redact(record.exc_text)
        if record.stack_info:
            record.stack_info = redact(record.stack_info)
        return True


class RedactingFormatter(logging.Formatter):
    """Formatter which also redacts tracebacks (tokens, phone numbers)."""

    def format(self, record: logging.LogRecord) -> str:
        """Format `record` and redact the complete output."""
        return redact(super().format(record))


class _BridgeHandler(logging.StreamHandler):
    """Stream handler installed by `setup_logging()`.

    A separate class makes it easy to find and replace the handler when
    `setup_logging()` gets called more than once.
    """


def _resolve_level(level: str | None) -> int:
    """Return the numeric log level for `level` or the environment."""
    if level is None:
        level = os.environ.get(LOG_LEVEL_ENV, "") or "INFO"
    name = level.strip().upper()
    if name not in LEVELS:
        raise ConfigError(
            f"invalid log level {level!r}; use one of {', '.join(LEVELS)}"
        )
    return LEVELS[name]


def setup_logging(level: str | None = None) -> int:
    """Configure the root logger and return the numeric level used.

    `level` overrides the `TGSB_LOG_LEVEL` environment variable; the default
    is INFO. Third party libraries are kept at WARNING for INFO and above,
    at INFO for DEBUG and only get full output with TRACE. Python warnings
    and uncaught exceptions are routed through logging as well.

    Raises `ConfigError` for unknown level names.
    """
    numeric = _resolve_level(level)
    root = logging.getLogger()
    # Every handler created here gets the redacting filter

    for handler in root.handlers[:]:
        if isinstance(handler, _BridgeHandler):
            root.removeHandler(handler)
    handler = _BridgeHandler(sys.stderr)
    handler.setFormatter(RedactingFormatter(LOG_FORMAT))
    handler.addFilter(RedactingFilter())
    root.addHandler(handler)
    root.setLevel(numeric)
    if numeric <= TRACE:
        library_level = logging.DEBUG
    elif numeric <= logging.DEBUG:
        library_level = logging.INFO
    else:
        library_level = logging.WARNING
    for name in NOISY_LOGGERS:
        logging.getLogger(name).setLevel(library_level)
    logging.captureWarnings(True)
    sys.excepthook = _log_uncaught_exception
    return numeric


def _log_uncaught_exception(
    exc_type: type[BaseException],
    exc_value: BaseException,
    traceback: TracebackType | None,
) -> None:
    """Log uncaught exceptions (installed as `sys.excepthook`)."""
    if issubclass(exc_type, KeyboardInterrupt):
        sys.__excepthook__(exc_type, exc_value, traceback)
        return
    logging.getLogger("tg_signal_bridge").critical(
        "Uncaught exception", exc_info=(exc_type, exc_value, traceback)
    )
