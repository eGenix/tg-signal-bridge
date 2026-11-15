"""Tests for the logging setup."""

import io
import logging
import sys
import warnings

import pytest

from tg_signal_bridge.logs import (
    NOISY_LOGGERS,
    TRACE,
    RedactingFilter,
    redact,
    redact_secrets,
    safe_event_id,
    setup_logging,
)
from tg_signal_bridge.model import ConfigError

TOKEN = "123456789:AAH4xyzABCDEFGHIJKLMNOPQRSTUVWXYZ_-ab"


class Output:
    """Access to the captured stderr output."""

    capsys: pytest.CaptureFixture

    def __init__(self, capsys: pytest.CaptureFixture) -> None:
        """Wrap `capsys`."""
        self.capsys = capsys

    def getvalue(self) -> str:
        """Return the stderr output captured so far."""
        return self.capsys.readouterr().err


@pytest.fixture
def stream(monkeypatch, capsys):
    """Capture stderr and restore the root logger afterwards."""
    root = logging.getLogger()
    saved_handlers = root.handlers[:]
    saved_level = root.level
    saved_lib_levels = {name: logging.getLogger(name).level for name in NOISY_LOGGERS}
    monkeypatch.delenv("TGSB_LOG_LEVEL", raising=False)
    # Restored by monkeypatch, since setup_logging() replaces it
    monkeypatch.setattr(sys, "excepthook", sys.excepthook)
    yield Output(capsys)
    logging.captureWarnings(False)
    for handler in root.handlers[:]:
        if handler not in saved_handlers:
            root.removeHandler(handler)
    root.setLevel(saved_level)
    for name, level in saved_lib_levels.items():
        logging.getLogger(name).setLevel(level)


def test_trace_level_registered():
    """TRACE is a named level below DEBUG."""
    assert TRACE == 5
    assert logging.getLevelName(TRACE) == "TRACE"


def test_default_level_is_info(stream):
    """Without configuration, INFO is used and libraries are quiet."""
    setup_logging()
    assert logging.getLogger().level == logging.INFO
    assert logging.getLogger("httpx").level == logging.WARNING
    assert logging.getLogger("telegram").level == logging.WARNING
    logging.getLogger("tgsb.test").info("hello")
    logging.getLogger("tgsb.test").debug("hidden")
    output = stream.getvalue()
    assert "INFO" in output and "tgsb.test" in output and "hello" in output
    assert "hidden" not in output


@pytest.mark.parametrize(
    ("value", "level"),
    [
        ("TRACE", TRACE),
        ("debug", logging.DEBUG),
        ("Info", logging.INFO),
        ("WARNING", logging.WARNING),
        ("ERROR", logging.ERROR),
    ],
)
def test_level_from_env(stream, monkeypatch, value, level):
    """`TGSB_LOG_LEVEL` selects the level."""
    monkeypatch.setenv("TGSB_LOG_LEVEL", value)
    setup_logging()
    assert logging.getLogger().level == level


def test_argument_overrides_env(stream, monkeypatch):
    """An explicit level wins over the environment."""
    monkeypatch.setenv("TGSB_LOG_LEVEL", "ERROR")
    setup_logging("TRACE")
    assert logging.getLogger().level == TRACE
    assert logging.getLogger("httpx").level == logging.DEBUG
    logging.getLogger("tgsb.test").log(TRACE, "deep")
    output = stream.getvalue()
    assert "TRACE" in output and "deep" in output


def test_invalid_level(stream):
    """Unknown level names are rejected."""
    with pytest.raises(ConfigError, match="LOUD"):
        setup_logging("LOUD")


def test_setup_is_idempotent(stream):
    """Calling setup twice does not duplicate output."""
    setup_logging()
    setup_logging()
    logging.getLogger("tgsb.test").warning("once")
    assert stream.getvalue().count("once") == 1


def test_redact():
    """Bot tokens are removed from text."""
    url = f"https://api.telegram.org/bot{TOKEN}/getUpdates"
    assert TOKEN not in redact(url)
    assert "getUpdates" in redact(url)
    assert redact("message 12:34 ok") == "message 12:34 ok"


def test_tokens_redacted_in_output(stream):
    """Tokens never show up in log output, also not in tracebacks."""
    setup_logging()
    log = logging.getLogger("httpx")
    log.warning("HTTP Request: POST https://api.telegram.org/bot%s/x", TOKEN)
    try:
        raise RuntimeError(f"failed for {TOKEN}")
    except RuntimeError:
        logging.getLogger("tgsb.test").exception("boom %s", TOKEN)
    output = stream.getvalue()
    assert TOKEN not in output
    assert "boom" in output and "RuntimeError" in output


def test_redact_url_encoded():
    """URL-encoded tokens (":" as "%3A") are removed as well."""
    encoded = TOKEN.replace(":", "%3A")
    assert encoded not in redact(f"url?token={encoded}&x=1")
    assert TOKEN.replace(":", "%3a") not in redact(TOKEN.replace(":", "%3a"))


def test_filter_survives_bad_format_args():
    """Broken format arguments never raise into the caller."""
    record = logging.LogRecord(
        "x", logging.INFO, __file__, 1, "value %d for " + TOKEN, ("abc",), None
    )
    assert RedactingFilter().filter(record) is True
    message = record.getMessage()
    assert "value %d for" in message
    assert TOKEN not in message
    record = logging.LogRecord("x", logging.INFO, __file__, 1, "%s %s", (TOKEN,), None)
    assert RedactingFilter().filter(record) is True
    assert TOKEN not in record.getMessage()


def test_bad_format_args_logged(stream):
    """A log call with bad arguments still produces (redacted) output."""
    setup_logging()
    # Feed our handler directly: pytest's own capture handler re-raises
    # format errors on purpose
    (handler,) = [h for h in logging.getLogger().handlers if h.filters]
    record = logging.LogRecord(
        "tgsb.test", logging.WARNING, __file__, 1, "count %d %s", ("x", TOKEN), None
    )
    handler.handle(record)
    output = stream.getvalue()
    assert "count %d" in output
    assert TOKEN not in output


def test_filter_redacts_cached_exc_text():
    """The cached traceback text seen by other handlers is redacted."""
    try:
        raise RuntimeError(f"failed for {TOKEN}")
    except RuntimeError:
        exc_info = sys.exc_info()
    record = logging.LogRecord("x", logging.ERROR, __file__, 1, "boom", (), exc_info)
    RedactingFilter().filter(record)
    assert record.exc_text and "RuntimeError" in record.exc_text
    assert TOKEN not in record.exc_text
    # A plain formatter of another handler reuses the redacted text
    assert TOKEN not in logging.Formatter().format(record)
    # Pre-cached text gets redacted too
    record.exc_text = f"cached {TOKEN}"
    RedactingFilter().filter(record)
    assert record.exc_text == "cached <redacted-token>"


def test_other_handler_sees_redacted_record(stream):
    """Handlers added after setup see redacted messages and tracebacks."""
    setup_logging()
    buffer = io.StringIO()
    extra = logging.StreamHandler(buffer)
    logging.getLogger().addHandler(extra)
    try:
        try:
            raise RuntimeError(TOKEN)
        except RuntimeError:
            logging.getLogger("tgsb.test").exception("boom %s", TOKEN)
    finally:
        logging.getLogger().removeHandler(extra)
    assert "boom" in buffer.getvalue()
    assert TOKEN not in buffer.getvalue()


def test_excepthook_installed(stream):
    """Uncaught exceptions are logged, with tokens redacted."""
    setup_logging()
    try:
        raise RuntimeError(f"uncaught {TOKEN}")
    except RuntimeError:
        sys.excepthook(*sys.exc_info())
    output = stream.getvalue()
    assert "Uncaught exception" in output and "RuntimeError" in output
    assert TOKEN not in output


def test_warnings_captured(stream):
    """Python warnings go through logging."""
    setup_logging()
    with warnings.catch_warnings():
        warnings.simplefilter("always")
        warnings.warn(f"deprecated {TOKEN}", DeprecationWarning, stacklevel=1)
    output = stream.getvalue()
    assert "py.warnings" in output and "deprecated" in output
    assert TOKEN not in output


@pytest.mark.parametrize(
    ("event_id", "expected"),
    [
        (
            "signal:+4912345678:1700000000000:msg",
            "signal:+********78:1700000000000:msg",
        ),
        ("telegram:update:123", "telegram:update:123"),
        ("signal:1b2c3d4e-uuid:17:msg", "signal:1b2c3d4e-uuid:17:msg"),
        ("a:+12:b", "a:+12:b"),
        ("+491234 and +499876", "+****34 and +****76"),
    ],
)
def test_safe_event_id(event_id, expected):
    """Phone numbers in event IDs are masked, keeping the last 2 digits."""
    assert safe_event_id(event_id) == expected


def test_redact_masks_phone_numbers():
    """Phone numbers (+ and 7-15 digits) are masked, keeping 2 digits."""
    assert redact("from +4915100000002 ok") == "from +***********02 ok"
    assert redact("short +123456 stays") == "short +123456 stays"
    assert redact("+1234567890123456 too long") == "+1234567890123456 too long"


def test_phone_numbers_masked_in_output(stream):
    """Phone numbers never show up in log output, tracebacks included."""
    setup_logging()
    log = logging.getLogger("tgsb.test")
    log.warning("message from %s", "+4915100000002")
    try:
        raise RuntimeError("failed for +4915100000003")
    except RuntimeError:
        log.exception("boom")
    output = stream.getvalue()
    assert "+4915100000002" not in output
    assert "+4915100000003" not in output
    assert "+***********02" in output and "+***********03" in output


def test_redact_secrets_keeps_phone_numbers():
    """`redact_secrets` removes tokens only; numbers stay readable."""
    text = f"account +4915112345678 token {TOKEN}"
    result = redact_secrets(text)
    assert "+4915112345678" in result
    assert TOKEN not in result
    assert "+4915112345678" not in redact(text)
