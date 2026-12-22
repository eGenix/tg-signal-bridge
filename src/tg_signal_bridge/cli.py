"""Helper CLI `tgsb` for running, setting up and maintaining the bridge.

The commands are grouped in sub commands (`config`, `pairs`, `telegram`,
`signal`, `users`, `db`) plus the top level commands `run`, `health`,
`status` and `version`. Async code runs via `asyncio.run()`.

Errors are printed to stderr with a short hint and map to these exit
codes:

- 0: success
- 1: failure (check failed, bridge unhealthy, nothing found)
- 2: usage and argument errors (unknown pair, invalid ID, ...)
- 3: configuration error
- 4: service unavailable (Telegram or signal-cli not reachable); for
  `health --quick --only/--started-after`: not yet checked
- 5: request rejected (e.g. invalid token, RPC error, captcha required)
- 6: degraded pairs (full `health` check only)

These are not Nagios plugin semantics.

The Telegram bot token is never printed: it is only read from the
environment, and all output passes the token redaction of the logging
module. Phone numbers are shown in full for the operator's own account
and commands, but masked for other users (e.g. `users list`).
"""

import asyncio
import contextlib
import functools
import json
import logging
import os
import re
import signal
import sys
import uuid
from collections.abc import AsyncIterator, Callable, Coroutine
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Any, NoReturn

import tomlkit
import typer
from pydantic import ValidationError
from rich.console import Console
from rich.table import Table
from rich.text import Text
from typer.exceptions import TyperException

from . import __version__
from .bridge import Bridge
from .config import (
    CONFIG_PATH_ENV,
    TELEGRAM_TOKEN_ENV,
    Config,
    ConfigFile,
    ForwardConfig,
    PairConfig,
    default_config_path,
    load_config,
    telegram_token,
    write_example_config,
)
from .health import (
    STATUS_INTERVAL,
    STATUS_MAX_AGE,
    CheckResult,
    HealthReport,
    StatusFileError,
    degraded_warnings,
    full_health,
    quick_health,
    read_status,
    status_age,
    status_heartbeat,
    status_path,
    write_current_status,
)
from .logs import LOG_LEVEL_ENV, cli_command, redact, redact_secrets, setup_logging
from .model import (
    BridgeError,
    ConfigError,
    ContentType,
    PermanentError,
    Platform,
    Side,
    TransientError,
)
from .signal_rpc import SignalRpcClient, SignalRpcError
from .signal_side import SignalSide
from .store import Store, StoreError
from .telegram_side import TelegramSide

log = logging.getLogger(__name__)

### Exit codes

EXIT_OK = 0
EXIT_FAILURE = 1
EXIT_DEGRADED = 6
EXIT_USAGE = 2
EXIT_CONFIG = 3
EXIT_UNAVAILABLE = 4
EXIT_REJECTED = 5

#: Page for solving the Signal registration captcha
CAPTCHA_URL = "https://signalcaptchas.org/registration/generate.html"
#: Page for solving a Signal rate limit challenge (PROOF_REQUIRED)
CHALLENGE_URL = "https://signalcaptchas.org/challenge/generate.html"
#: Prefix of Signal group invite links
GROUP_LINK_PREFIX = "https://signal.group/"
#: Seconds CLI edits wait for the config lock
LOCK_TIMEOUT = 30.0
#: Note printed after edits the running bridge picks up by itself
LIVE_NOTE = "The running bridge stops forwarding this pair within about 30 seconds."
#: Note printed after edits which need a restart
RESTART_NOTE = "Restart the bridge to apply the change (just restart)."

# JSON-RPC "method not found" error code
_METHOD_NOT_FOUND = -32601
# Bytes per MB, used for the media size settings
_MB = 1024 * 1024
# Phone numbers in E.164 format
_PHONE_RE = re.compile(r"\+[1-9][0-9]{6,14}")

HELP = """\
Bridge messages between Telegram groups and Signal groups.

Setup: `config init`, `telegram check`, `telegram chats`, `signal register`,
`signal verify`, `signal groups`, `pairs add`. Operation: `run`, `status`,
`health`, `db cleanup`.
"""

app = typer.Typer(
    name="tgsb",
    help=HELP,
    no_args_is_help=True,
    add_completion=False,
    # Tracebacks must never show local variables such as the bot token;
    # unexpected errors are logged via the redacting logger instead
    pretty_exceptions_enable=False,
    pretty_exceptions_show_locals=False,
)
config_app = typer.Typer(help="Create, validate and show the config file.")
pairs_app = typer.Typer(help="Manage the bridged group pairs in the config.")
telegram_app = typer.Typer(help="Check the Telegram bot and list its chats.")
signal_app = typer.Typer(help="Register and inspect the Signal account.")
users_app = typer.Typer(help="Link Telegram and Signal users (for mentions).")
db_app = typer.Typer(help="Database maintenance.")
for _sub_app, _name in (
    (config_app, "config"),
    (pairs_app, "pairs"),
    (telegram_app, "telegram"),
    (signal_app, "signal"),
    (users_app, "users"),
    (db_app, "db"),
):
    app.add_typer(_sub_app, name=_name, no_args_is_help=True)


### State and helpers


@dataclass(slots=True)
class CliState:
    """Global options, stored in the typer context."""

    # Path of the config file
    config_path: Path
    # Log level given on the command line, None for the default
    log_level: str | None = None


class CliError(BridgeError):
    """An error with a specific exit code and hint for the user."""

    # Exit code used for this error
    exit_code: int = EXIT_FAILURE
    # Short hint printed below the error, if any
    hint: str = ""

    def __init__(self, message: str, *, hint: str = "", exit_code: int = 1) -> None:
        """Create the error with a `hint` and an `exit_code`."""
        super().__init__(message)
        self.hint = hint
        self.exit_code = exit_code


class ArgumentError(CliError):
    """A command line argument does not fit the config (exit code 2)."""

    def __init__(self, message: str, *, hint: str = "") -> None:
        """Create the error with an optional `hint`."""
        super().__init__(
            f"invalid argument: {message}", hint=hint, exit_code=EXIT_USAGE
        )


def _out() -> Console:
    """Return a console for normal output (stdout)."""
    return Console(soft_wrap=True, highlight=False)


def _err() -> Console:
    """Return a console for errors and warnings (stderr)."""
    return Console(stderr=True, soft_wrap=True, highlight=False)


def _text(value: Any, style: str = "", *, mask: bool = False) -> Text:
    """Return `value` as rich `Text`, never interpreting markup.

    Chat titles and user names come from untrusted users, so they must
    not be parsed as rich markup. Bot tokens get redacted; with `mask`,
    phone numbers are masked, too (for data of other users).
    """
    text = "" if value is None else str(value)
    return Text(_mask(text) if mask else _redact(text), style=style)


def _redact(text: str) -> str:
    """Remove bot tokens from `text`, also the configured one literally.

    Phone numbers are kept: direct CLI output is for the operator, who
    needs the bridge's own account in hints and copy-paste commands. Some
    library errors quote the token, e.g. when it gets rejected.
    """
    text = redact_secrets(text)
    token = os.environ.get(TELEGRAM_TOKEN_ENV, "").strip()
    if token:
        text = text.replace(token, "<redacted-token>")
    return text


def _mask(text: str) -> str:
    """Like `_redact()`, but also mask phone numbers (other users' data)."""
    return redact(_redact(text))


def _stdin_is_tty() -> bool:
    """Return True if stdin is a terminal (prompts are possible)."""
    return sys.stdin.isatty()


def _phone_match(value: str) -> bool:
    """Return True if `value` is a complete E.164 phone number."""
    return _PHONE_RE.fullmatch(value) is not None


def _warn(message: str) -> None:
    """Print a warning to stderr."""
    _err().print(_text(f"Warning: {message}", "yellow"))


def _print_json(data: Any) -> None:
    """Print `data` as JSON to stdout (bot tokens redacted)."""
    typer.echo(_redact(json.dumps(data, indent=2, default=str)))


def _hint_for(error: BaseException) -> str:
    """Return a short hint for `error`."""
    message = str(error)
    if isinstance(error, CliError):
        return error.hint
    if isinstance(error, ConfigError):
        if "config file not found" in message:
            return f"create one with `{cli_command('config init')}` or pass --config"
        if "already exists" in message:
            return "use --force to overwrite it"
        if TELEGRAM_TOKEN_ENV in message:
            return f"set {TELEGRAM_TOKEN_ENV} in the environment (e.g. in .env)"
        return (
            f"fix the config file and check it with `{cli_command('config validate')}`"
        )
    if "no registration verification session" in message.lower():
        return f"request a code first with `{cli_command('signal register NUMBER')}`"
    if isinstance(error, TransientError):
        if "signal-cli" in message:
            return (
                "is the signal-cli daemon running (with docker compose: start it"
                " with `just signal-start`)? check [signal] rpc_host/rpc_port"
            )
        return "check the network connection and try again"
    return ""


def _exit_code_for(error: BaseException) -> int:
    """Return the exit code for `error`."""
    if isinstance(error, CliError):
        return error.exit_code
    if isinstance(error, ConfigError):
        return EXIT_CONFIG
    if isinstance(error, TransientError):
        return EXIT_UNAVAILABLE
    if isinstance(error, PermanentError):
        return EXIT_REJECTED
    return EXIT_FAILURE


def _fail(error: BaseException) -> NoReturn:
    """Print `error` with a hint to stderr and exit.

    The traceback is logged at DEBUG level (`--debug`).
    """
    log.debug("Traceback of the error below", exc_info=error)
    console = _err()
    console.print(_text(f"Error: {error}", "bold red"))
    hint = _hint_for(error)
    if hint:
        console.print(_text(f"Hint: {hint}", "dim"))
    raise typer.Exit(_exit_code_for(error))


def handle_errors[**P, R](func: Callable[P, R]) -> Callable[P, R]:
    """Decorator: report bridge errors with a hint and a clear exit code."""

    @functools.wraps(func)
    def wrapper(*args: P.args, **kwargs: P.kwargs) -> R:
        """Run the command, mapping bridge errors to exit codes."""
        try:
            return func(*args, **kwargs)
        except BridgeError as error:
            _fail(error)
        except typer.Exit, typer.Abort, TyperException:
            raise
        except Exception:
            # Documented catch-all: log unexpected errors via the redacting
            # log handler, so that secrets cannot leak in tracebacks
            log.exception("Command failed with an unexpected error")
            raise typer.Exit(EXIT_FAILURE) from None

    return wrapper


def _run_async[R](coro: Coroutine[Any, Any, R]) -> R:
    """Run `coro` in a new event loop and return its result."""
    return asyncio.run(coro)


def _state(ctx: typer.Context) -> CliState:
    """Return the global CLI state from the context."""
    return ctx.ensure_object(CliState)


def _load(ctx: typer.Context) -> Config:
    """Load and validate the config file."""
    return load_config(_state(ctx).config_path)


def _setup_logging(level: str | None, default: str) -> None:
    """Set up logging with `level`, the environment or `default`."""
    if level is None:
        level = os.environ.get(LOG_LEVEL_ENV, "").strip() or default
    setup_logging(level)


def _phone_number(value: str) -> str:
    """Typer callback: check that `value` is a phone number in E.164 format.

    Surrounding whitespace is stripped.
    """
    value = value.strip()
    if not _phone_match(value):
        raise typer.BadParameter("use the international format, e.g. +4915112345678")
    return value


### Side factories (replaced in tests)


def make_telegram_side(config: Config) -> TelegramSide:
    """Create the Telegram side; needs the bot token from the environment."""
    return TelegramSide(
        telegram_token(),
        config.telegram,
        config.bridge.media_dir,
        max_download_size=config.bridge.max_media_size_mb * _MB,
    )


def make_signal_side(config: Config) -> SignalSide:
    """Create the Signal side for the configured signal-cli daemon."""
    return SignalSide(
        config.signal,
        config.bridge.media_dir,
        max_download_size=config.signal.max_attachment_size_mb * _MB,
    )


@contextlib.asynccontextmanager
async def _signal_side(config: Config) -> AsyncIterator[SignalSide]:
    """Yield a Signal side for helper calls; disconnects afterwards."""
    side = make_signal_side(config)
    try:
        yield side
    finally:
        await side.stop()


async def _rpc(side: SignalSide) -> SignalRpcClient:
    """Return the connected RPC client of `side`."""
    if not side.client.connected:
        await side.client.connect()
    return side.client


@contextlib.asynccontextmanager
async def _store(config: Config, *, readonly: bool = False) -> AsyncIterator[Store]:
    """Yield the opened store; read-only stores are never created or migrated."""
    async with Store(config.bridge.database, readonly=readonly) as store:
        yield store


### Global options


def _version_callback(value: bool) -> None:
    """Print the version and exit (for `--version`)."""
    if value:
        typer.echo(f"tgsb {__version__}")
        raise typer.Exit()


@app.callback()
def main(
    ctx: typer.Context,
    config: Annotated[
        Path | None,
        typer.Option(
            "--config",
            "-c",
            envvar=CONFIG_PATH_ENV,
            help="Config file (default: /config/bridge.toml).",
            show_default=False,
        ),
    ] = None,
    log_level: Annotated[
        str | None,
        typer.Option(
            "--log-level",
            help=f"TRACE, DEBUG, INFO, WARNING or ERROR (env {LOG_LEVEL_ENV}).",
            show_default=False,
        ),
    ] = None,
    debug: Annotated[
        bool,
        typer.Option("--debug", help="Same as --log-level DEBUG; shows tracebacks."),
    ] = False,
    version: Annotated[
        bool,
        typer.Option(
            "--version", callback=_version_callback, is_eager=True, help="Show version."
        ),
    ] = False,
) -> None:
    """Set the global options and set up logging (with token redaction)."""
    if debug:
        log_level = "DEBUG"
    ctx.obj = CliState(config_path=config or default_config_path(), log_level=log_level)
    try:
        # Helper commands are quiet by default; `run` switches to INFO
        _setup_logging(log_level, "WARNING")
    except ConfigError as error:
        _fail(error)


@app.command()
def version() -> None:
    """Show the version."""
    typer.echo(f"tgsb {__version__}")


### run


async def _run_bridge(config_file: ConfigFile, status_interval: float) -> None:
    """Run the bridge until SIGTERM or SIGINT, writing the status file.

    The first status write (by the heartbeat, at once) records the start
    time as `started_at`.
    """
    started_at = datetime.now(UTC)
    config = config_file.config
    path = status_path(config)
    loop = asyncio.get_running_loop()
    stop = asyncio.Event()
    signals = (signal.SIGTERM, signal.SIGINT)
    previous = {sig: signal.getsignal(sig) for sig in signals}
    async with _store(config) as store:
        bridge = Bridge(
            config,
            store,
            make_telegram_side(config),
            make_signal_side(config),
            config_file=config_file,
        )
        for sig in signals:
            loop.add_signal_handler(sig, stop.set)
        bridge_task = asyncio.create_task(bridge.run(), name="bridge")
        stop_task = asyncio.create_task(stop.wait(), name="stop-signal")
        heartbeat = asyncio.create_task(
            status_heartbeat(
                path, bridge, store, interval=status_interval, started_at=started_at
            ),
            name="status-heartbeat",
        )
        try:
            await asyncio.wait(
                {bridge_task, stop_task}, return_when=asyncio.FIRST_COMPLETED
            )
            if stop.is_set():
                log.info("Termination signal received, shutting down")
                await bridge.shutdown()
            # Re-raises errors of the bridge, e.g. a side failing to start
            await bridge_task
        finally:
            for sig in signals:
                loop.remove_signal_handler(sig)
                signal.signal(sig, previous[sig])
            for task in (heartbeat, stop_task, bridge_task):
                task.cancel()
            await asyncio.gather(
                heartbeat, stop_task, bridge_task, return_exceptions=True
            )
            try:
                await write_current_status(path, bridge, store, started_at=started_at)
            except (OSError, BridgeError) as error:
                log.error("Cannot write final status file %s: %s", path, error)


@app.command()
@handle_errors
def run(
    ctx: typer.Context,
    status_interval: Annotated[
        float,
        typer.Option(hidden=True, min=0.01, help="Seconds between status updates."),
    ] = STATUS_INTERVAL,
) -> None:
    """Run the bridge until SIGTERM or SIGINT (used by the container).

    Writes a status file next to the database every 30 seconds, which is
    used by `tgsb status` and `tgsb health`.
    """
    _setup_logging(_state(ctx).log_level, "INFO")
    config_file = ConfigFile(_state(ctx).config_path)
    config_file.load()
    telegram_token()
    log.info("tg-signal-bridge %s starting", __version__)
    try:
        _run_async(_run_bridge(config_file, status_interval))
    except BridgeError:
        raise
    except Exception:
        # Documented catch-all: log unexpected errors via the redacting
        # log handler (so the bot token cannot leak in a traceback) and
        # exit non-zero, so that the container gets restarted
        log.exception("Bridge stopped by an unexpected error")
        raise typer.Exit(EXIT_FAILURE) from None
    log.info("tg-signal-bridge stopped")


### health and status


def _print_report(report: HealthReport) -> None:
    """Print the checks and warnings of a health report."""
    console = _out()
    for check in report.checks:
        label = _text("OK  ", "green") if check.ok else _text("FAIL", "bold red")
        console.print(Text.assemble(label, " ", _text(f"{check.name}: {check.detail}")))
    for warning in report.warnings:
        console.print(Text.assemble(_text("WARN", "yellow"), " ", _text(warning)))


async def _full_health(config: Config, max_age: float) -> HealthReport:
    """Run the full health check (status file plus live side checks).

    A missing bot token fails the Telegram check instead of aborting.
    """
    sides: list[Side] = []
    token_problem = None
    try:
        sides.append(make_telegram_side(config))
    except ConfigError as error:
        token_problem = CheckResult("telegram", False, str(error))
    signal_side = make_signal_side(config)
    sides.append(signal_side)
    try:
        report = await full_health(status_path(config), sides, max_age=max_age)
    finally:
        await signal_side.stop()
    if token_problem is not None:
        report.checks.insert(1, token_problem)
    return report


@app.command()
def health(
    ctx: typer.Context,
    quick: Annotated[
        bool,
        typer.Option(
            "--quick", help="Only check the status file (fast, no network access)."
        ),
    ] = False,
    json_output: Annotated[bool, typer.Option("--json", help="Output JSON.")] = False,
    max_age: Annotated[
        float, typer.Option(help="Maximum status file age in seconds.", min=1)
    ] = STATUS_MAX_AGE,
    only: Annotated[
        Platform | None,
        typer.Option(
            help="With --quick: only check status freshness and this side, which"
            " must have been checked healthy since the bridge start; other sides"
            " and degraded pairs are ignored."
        ),
    ] = None,
    started_after: Annotated[
        float | None,
        typer.Option(
            help="With --quick: the bridge must have started after this time"
            " (epoch seconds), e.g. the restart time of an upgrade. Until a fresh"
            " status of such a newer process exists (also for a missing, stale or"
            " stopped status), the result is 'not yet checked' (exit 4)."
        ),
    ] = None,
) -> None:
    """Check the bridge health.

    The quick check (used as container health check) evaluates the status
    file written by `tgsb run`: it must be fresh, the bridge must be
    running and both sides must be healthy. Degraded pairs (a single chat
    not available) only give a warning. The full check also checks the
    Telegram bot token and the signal-cli daemon and account live.

    Exit codes: 0 healthy (quick check: also with degraded pairs),
    1 unhealthy (bridge not running, status missing, invalid or stale, side
    down, config error), 2 usage error, 4 not yet checked (--only side not
    checked since the bridge start, or bridge not started after
    --started-after), 6 degraded pairs (full check only). These are not
    Nagios plugin semantics.
    """
    if (only is not None or started_after is not None) and not quick:
        raise typer.BadParameter(
            "--only and --started-after work together with --quick only",
            param_hint="--only/--started-after",
        )
    try:
        config = _load(ctx)
    except ConfigError as error:
        report = HealthReport([CheckResult("config", False, str(error))])
    else:
        if quick:
            report = quick_health(
                status_path(config),
                max_age=max_age,
                only=only,
                started_after=(
                    None
                    if started_after is None
                    else datetime.fromtimestamp(started_after, UTC)
                ),
            )
        else:
            report = _run_async(_full_health(config, max_age))
    if json_output:
        _print_json(report.to_dict())
    else:
        _print_report(report)
    if not report.ok:
        raise typer.Exit(EXIT_UNAVAILABLE if report.pending else EXIT_FAILURE)
    if report.degraded and not quick:
        raise typer.Exit(EXIT_DEGRADED)


async def _store_stats(config: Config) -> dict[str, int] | str:
    """Return the store stats, or a short note why there are none.

    The store is opened read-only, so it is neither created nor migrated.
    """
    if not config.bridge.database.exists():
        return "not created yet"
    try:
        async with _store(config, readonly=True) as store:
            return await store.stats()
    except StoreError as error:
        if "needs a migration" in str(error):
            return "outdated schema"
        return str(error)


def _print_status(
    config: Config, status: dict, *, max_age: float = STATUS_MAX_AGE
) -> None:
    """Print a validated status file content in human friendly form.

    Degraded pairs are also shown for stale status files, marked "(stale)".
    """
    console = _out()
    bridge = status["bridge"]
    age = status_age(status)
    stale = abs(age) > max_age
    state = "running" if bridge["running"] else "not running"
    console.print(
        _text(
            f"Bridge {state} (version {status['version']}, pid {status['pid']}),"
            f" status updated {age:.0f} s ago" + (" (stale)" if stale else ""),
            "bold red" if stale else "bold",
        )
    )
    for name, side in sorted(bridge["sides"].items()):
        ok = side["ok"]
        style = "green" if ok else ("yellow" if ok is None else "bold red")
        label = {True: "ok", False: "DOWN", None: "unknown"}[ok]
        detail = side.get("detail") or ""  # informational only
        console.print(_text(f"  {name}: {label} - {detail}", style))
    warnings = degraded_warnings(status)
    if warnings:
        console.print(_text(f"Degraded pairs: {len(warnings)}", "bold red"))
        for warning in warnings:
            suffix = " (stale)" if stale else ""
            console.print(_text(f"  {warning}{suffix}", "red"))
    pairs = bridge["pairs"]
    queues = bridge["queues"]
    table = Table(title="Pairs")
    for column in ("Pair", "Enabled", "State", "Queued", "Last error"):
        table.add_column(column, overflow="fold")
    enabled = {pair.name: pair.enabled for pair in config.pairs}
    for name in sorted(set(pairs) | set(enabled)):
        queued = sum(v for k, v in queues.items() if k.split(":", 1)[0] == name)
        if name not in pairs:
            pair_state, error = _text("unknown", "yellow"), ""
        else:
            info = pairs[name]
            if info["degraded"] is not None:
                pair_state = _text("degraded", "bold red")
            else:
                pair_state = _text("ok", "green")
            error = info["last_error"] or ""
            if error and info["last_error_at"]:
                error = f"{error} ({info['last_error_at']})"
        if name in enabled:
            enabled_text = "yes" if enabled[name] else "no"
        else:
            enabled_text = "not configured"
        table.add_row(
            _text(name), _text(enabled_text), pair_state, _text(queued), _text(error)
        )
    console.print(table)
    counters = bridge["counters"]
    if counters:
        console.print(
            _text(
                "Counters: "
                + ", ".join(f"{k}={v}" for k, v in sorted(counters.items()))
            )
        )


def _print_stats(stats: dict[str, int] | str) -> None:
    """Print store statistics (or the note why there are none)."""
    console = _out()
    if isinstance(stats, str):
        console.print(_text(f"Database: {stats}"))
        return
    table = Table(title="Database")
    table.add_column("Table")
    table.add_column("Rows", justify="right")
    for name, count in sorted(stats.items()):
        table.add_row(_text(name), _text(count))
    console.print(table)


@app.command()
@handle_errors
def status(
    ctx: typer.Context,
    json_output: Annotated[bool, typer.Option("--json", help="Output JSON.")] = False,
) -> None:
    """Show the bridge status: sides, pairs, queues, errors and counters.

    Exit code 1 if the bridge is not running or unhealthy.
    """
    config = _load(ctx)
    path = status_path(config)
    stats = _run_async(_store_stats(config))
    report = quick_health(path)
    try:
        current = read_status(path)
    except StatusFileError as error:
        current = None
        problem = str(error)
    if json_output:
        _print_json(
            {
                "status": current,
                "healthy": report.ok,
                **report.to_dict(),
                "store": None if isinstance(stats, str) else stats,
                "store_note": stats if isinstance(stats, str) else None,
            }
        )
    else:
        if current is None:
            _out().print(_text(f"Bridge not running: {problem}", "bold red"))
        else:
            _print_status(config, current)
            if not report.ok:
                _print_report(report)
        _print_stats(stats)
    if not report.ok:
        raise typer.Exit(EXIT_FAILURE)


### config


@config_app.command("init")
@handle_errors
def config_init(
    ctx: typer.Context,
    force: Annotated[
        bool, typer.Option("--force", help="Overwrite an existing file.")
    ] = False,
) -> None:
    """Write an example config file to edit."""
    path = _state(ctx).config_path
    path.parent.mkdir(parents=True, exist_ok=True)
    write_example_config(path, overwrite=force)
    _out().print(_text(f"Wrote example config to {path}"))
    _out().print(
        _text(f"Edit it, then check it with `{cli_command('config validate')}`.")
    )


@config_app.command("validate")
@handle_errors
def config_validate(ctx: typer.Context) -> None:
    """Validate the config file."""
    config = _load(ctx)
    enabled = sum(1 for pair in config.pairs if pair.enabled)
    _out().print(
        _text(
            f"Config OK: {len(config.pairs)} pair(s), {enabled} enabled,"
            f" Signal account {config.signal.account}",
            "green",
        )
    )
    if not os.environ.get(TELEGRAM_TOKEN_ENV, "").strip():
        _warn(f"{TELEGRAM_TOKEN_ENV} is not set; the bridge needs it to run")


def _drop_none(value: Any) -> Any:
    """Remove None values from nested dicts (TOML has no null)."""
    if isinstance(value, dict):
        return {k: _drop_none(v) for k, v in value.items() if v is not None}
    if isinstance(value, list):
        return [_drop_none(v) for v in value]
    return value


@config_app.command("show")
@handle_errors
def config_show(
    ctx: typer.Context,
    json_output: Annotated[bool, typer.Option("--json", help="Output JSON.")] = False,
) -> None:
    """Show the effective config including defaults (secrets are not shown)."""
    config = _load(ctx)
    data = _drop_none(config.model_dump(mode="json"))
    token_set = bool(os.environ.get(TELEGRAM_TOKEN_ENV, "").strip())
    if json_output:
        _print_json({"config": data, "telegram_token_set": token_set})
        return
    typer.echo(f"# Config file: {_state(ctx).config_path}")
    typer.echo(
        f"# {TELEGRAM_TOKEN_ENV}: {'set' if token_set else 'not set'}"
        " (from the environment, never shown)"
    )
    typer.echo(tomlkit.dumps(data))


@config_app.command("set-account")
@handle_errors
def config_set_account(
    ctx: typer.Context,
    number: Annotated[
        str,
        typer.Argument(
            help="Phone number of the bridge account (international format).",
            callback=_phone_number,
        ),
    ],
) -> None:
    """Set the Signal account number (`account` in the `signal` section)."""
    config_file = _config_file(ctx)
    with config_file.locked(timeout=LOCK_TIMEOUT, on_wait=_lock_notice):
        changed = config_file.set_signal_account(number)
    if not changed:
        _out().print(_text(f"Signal account is already {number}"))
        return
    _out().print(_text(f"Signal account set to {number}", "green"))
    _note(RESTART_NOTE)


### pairs


@pairs_app.command("list")
@handle_errors
def pairs_list(
    ctx: typer.Context,
    json_output: Annotated[bool, typer.Option("--json", help="Output JSON.")] = False,
) -> None:
    """List the configured group pairs."""
    config = _load(ctx)
    rows = [
        {
            "name": pair.name,
            "enabled": pair.enabled,
            "telegram_chat_id": pair.telegram_chat_id,
            "signal_group_id": pair.signal_group_id,
            "disabled_types": sorted(
                str(ct) for ct in set(ContentType) - pair.enabled_types()
            ),
        }
        for pair in config.pairs
    ]
    if json_output:
        _print_json(rows)
        return
    if not rows:
        _out().print(
            _text(f"No pairs configured; add one with `{cli_command('pairs add')}`.")
        )
        return
    table = Table(title="Group pairs")
    for column in ("Name", "Enabled", "Telegram chat", "Signal group", "Disabled"):
        table.add_column(column, overflow="fold")
    for row in rows:
        table.add_row(
            _text(row["name"]),
            _text("yes" if row["enabled"] else "no"),
            _text(row["telegram_chat_id"]),
            _text(row["signal_group_id"]),
            _text(", ".join(row["disabled_types"]) or "-"),
        )
    _out().print(table)


def _validation_problems(error: ValidationError) -> str:
    """Return the problems of a pydantic error as one line."""
    return "; ".join(
        f"{'.'.join(str(loc) for loc in item['loc'])}: {item['msg']}"
        for item in error.errors()
    )


def _pair_from_options(
    name: str,
    telegram_chat_id: int,
    signal_group_id: str,
    disable: list[ContentType],
    enabled: bool,
) -> PairConfig:
    """Build a validated `PairConfig`; raises `ArgumentError` if invalid."""
    try:
        forward = ForwardConfig(**{str(ct): False for ct in disable})
        return PairConfig(
            name=name,
            telegram_chat_id=telegram_chat_id,
            signal_group_id=signal_group_id,
            enabled=enabled,
            forward=forward,
        )
    except ValidationError as error:
        raise ArgumentError(f"pair: {_validation_problems(error)}") from None


def _check_new_pair(config: Config, pair: PairConfig) -> None:
    """Raise `ArgumentError` if `pair` conflicts with configured pairs."""
    for other in config.pairs:
        if other.name == pair.name:
            problem = f"pair name {pair.name!r} is already used"
        elif other.telegram_chat_id == pair.telegram_chat_id:
            problem = (
                f"Telegram chat {pair.telegram_chat_id} is already used by"
                f" pair {other.name!r}"
            )
        elif other.signal_group_id == pair.signal_group_id:
            problem = f"the Signal group is already used by pair {other.name!r}"
        else:
            continue
        raise ArgumentError(problem, hint=f"see `{cli_command('pairs list')}`")


def _require_pair(config: Config, name: str) -> PairConfig:
    """Return the pair `name`; raises `ArgumentError` if unknown."""
    for pair in config.pairs:
        if pair.name == name:
            return pair
    raise ArgumentError(
        f"unknown pair {name!r}", hint=f"see `{cli_command('pairs list')}`"
    )


async def _check_pair(config: Config, pair: PairConfig) -> list[str]:
    """Check that the bot and the Signal account can access the pair's chats.

    Returns a list of problems (empty if fine).
    """
    problems = []
    telegram = make_telegram_side(config)
    try:
        info = await telegram.check_chat(pair.telegram_chat_id)
    except BridgeError as error:
        problems.append(f"Telegram chat {pair.telegram_chat_id}: {error}")
    else:
        if not info["is_admin"]:
            problems.append(
                f"Telegram chat {pair.telegram_chat_id}: the bot is not an admin"
                " (needed for reactions and deleting messages)"
            )
    async with _signal_side(config) as side:
        groups = await side.list_groups()
    if pair.signal_group_id not in {group["id"] for group in groups}:
        problems.append(
            f"Signal group {pair.signal_group_id}: the account is not a member"
            f" (see `{cli_command('signal groups')}`)"
        )
    return problems


def _note(text: str) -> None:
    """Tell the user how the running bridge picks up a config change."""
    _out().print(_text(text, "dim"))


def _lock_notice() -> None:
    """Tell the user that another process holds the config lock."""
    _err().print(_text("waiting for config lock…", "yellow"))


def _config_file(ctx: typer.Context) -> ConfigFile:
    """Return an editor for the config file (use with `locked()`)."""
    return ConfigFile(_state(ctx).config_path)


@pairs_app.command("add")
@handle_errors
def pairs_add(
    ctx: typer.Context,
    name: Annotated[str, typer.Argument(help="Unique name of the pair.")],
    telegram_chat_id: Annotated[
        int, typer.Option(help="Telegram chat ID (see `tgsb telegram chats`).")
    ],
    signal_group_id: Annotated[
        str, typer.Option(help="Signal group ID (see `tgsb signal groups`).")
    ],
    disable: Annotated[
        list[ContentType] | None,
        typer.Option(help="Content type not to forward; can be repeated."),
    ] = None,
    disabled: Annotated[
        bool, typer.Option("--disabled", help="Add the pair disabled.")
    ] = False,
    check: Annotated[
        bool,
        typer.Option(
            "--check", help="Check that the bot and the Signal account see the chats."
        ),
    ] = False,
) -> None:
    """Add a group pair to the config file."""
    pair = _pair_from_options(
        name, telegram_chat_id, signal_group_id, disable or [], not disabled
    )
    config = _load(ctx)
    _check_new_pair(config, pair)
    if check:
        # Network checks run before taking the config lock
        problems = _run_async(_check_pair(config, pair))
        if problems:
            for problem in problems:
                _err().print(_text(f"Problem: {problem}", "red"))
            raise CliError(
                "pair not added, the checks failed",
                hint="fix the problems or add the pair without --check",
            )
    config_file = _config_file(ctx)
    with config_file.locked(timeout=LOCK_TIMEOUT, on_wait=_lock_notice) as current:
        _check_new_pair(current, pair)
        config_file.add_pair(pair)
    _out().print(_text(f"Added pair {name}", "green"))
    _note(RESTART_NOTE)


@pairs_app.command("remove")
@handle_errors
def pairs_remove(
    ctx: typer.Context,
    name: Annotated[str, typer.Argument(help="Name of the pair.")],
) -> None:
    """Remove a group pair from the config file."""
    config_file = _config_file(ctx)
    with config_file.locked(timeout=LOCK_TIMEOUT, on_wait=_lock_notice) as config:
        _require_pair(config, name)
        config_file.remove_pair(name)
    _out().print(_text(f"Removed pair {name}", "green"))
    _note(LIVE_NOTE)


def _set_enabled(ctx: typer.Context, name: str, enabled: bool) -> None:
    """Enable or disable the pair `name` in the config file."""
    config_file = _config_file(ctx)
    word = "enabled" if enabled else "disabled"
    with config_file.locked(timeout=LOCK_TIMEOUT, on_wait=_lock_notice) as config:
        _require_pair(config, name)
        changed = config_file.set_pair_enabled(name, enabled)
    if not changed:
        _out().print(_text(f"Pair {name} is already {word}"))
        return
    _out().print(_text(f"Pair {name} {word}", "green"))
    _note(RESTART_NOTE if enabled else LIVE_NOTE)


@pairs_app.command("enable")
@handle_errors
def pairs_enable(
    ctx: typer.Context,
    name: Annotated[str, typer.Argument(help="Name of the pair.")],
) -> None:
    """Enable a group pair."""
    _set_enabled(ctx, name, True)


@pairs_app.command("disable")
@handle_errors
def pairs_disable(
    ctx: typer.Context,
    name: Annotated[str, typer.Argument(help="Name of the pair.")],
) -> None:
    """Disable a group pair (keeps it in the config)."""
    _set_enabled(ctx, name, False)


@pairs_app.command("set")
@handle_errors
def pairs_set(
    ctx: typer.Context,
    name: Annotated[str, typer.Argument(help="Name of the pair.")],
    enable: Annotated[
        list[ContentType] | None,
        typer.Option(help="Content type to forward; can be repeated."),
    ] = None,
    disable: Annotated[
        list[ContentType] | None,
        typer.Option(help="Content type not to forward; can be repeated."),
    ] = None,
) -> None:
    """Change which content types a pair forwards."""
    enable, disable = enable or [], disable or []
    if not enable and not disable:
        raise typer.BadParameter("give --enable and/or --disable", param_hint="TYPE")
    both = sorted(str(ct) for ct in set(enable) & set(disable))
    if both:
        raise ArgumentError(f"both enabled and disabled: {', '.join(both)}")
    flags: dict[ContentType | str, bool] = {ct: True for ct in enable}
    flags.update({ct: False for ct in disable})
    config_file = _config_file(ctx)
    with config_file.locked(timeout=LOCK_TIMEOUT, on_wait=_lock_notice) as config:
        _require_pair(config, name)
        changed = config_file.set_pair_forward(name, flags)
    if not changed:
        _out().print(_text(f"Pair {name} unchanged"))
        return
    _out().print(_text(f"Pair {name} updated", "green"))
    _note(RESTART_NOTE)


### telegram


async def _telegram_check(config: Config) -> dict[str, Any]:
    """Collect bot info, per pair chat rights and the problems found."""
    side = make_telegram_side(config)
    bot = await side.check_bot()
    problems = []
    warnings = []
    if not bot["can_read_all_group_messages"]:
        warnings.append(
            "privacy mode is enabled: the bot only sees all messages in chats"
            " where it is admin (disable it via @BotFather /setprivacy)"
        )
    chats: dict[str, dict[str, Any]] = {}
    for pair in config.pairs:
        try:
            info = await side.check_chat(pair.telegram_chat_id)
        except BridgeError as error:
            chats[pair.name] = {"id": pair.telegram_chat_id, "error": str(error)}
            problems.append(f"{pair.name}: {error}")
            continue
        chats[pair.name] = info
        if not info["is_admin"]:
            problems.append(
                f"{pair.name}: the bot is not admin in {info['title']!r}"
                " (needed for reaction updates and deleting messages)"
            )
        elif not info["can_delete_messages"]:
            problems.append(
                f"{pair.name}: the bot may not delete messages in {info['title']!r}"
            )
        if not info["can_read_messages"]:
            problems.append(
                f"{pair.name}: the bot cannot read all messages in"
                f" {info['title']!r} (privacy mode)"
            )
    return {"bot": bot, "chats": chats, "problems": problems, "warnings": warnings}


@telegram_app.command("check")
@handle_errors
def telegram_check(
    ctx: typer.Context,
    json_output: Annotated[bool, typer.Option("--json", help="Output JSON.")] = False,
) -> None:
    """Check the bot token, privacy mode and the bot's rights in all chats.

    Exit code 1 if problems were found.
    """
    config = _load(ctx)
    result = _run_async(_telegram_check(config))
    if json_output:
        _print_json(result)
    else:
        console = _out()
        bot = result["bot"]
        console.print(_text(f"Bot @{bot['username']} ({bot['name']}, id {bot['id']})"))
        privacy = "disabled" if bot["can_read_all_group_messages"] else "enabled"
        console.print(_text(f"Privacy mode: {privacy}"))
        table = Table(title="Configured chats")
        for column in ("Pair", "Chat", "Title", "Admin", "Delete", "Read all"):
            table.add_column(column, overflow="fold")
        for name, info in result["chats"].items():
            if "error" in info:
                table.add_row(
                    _text(name), _text(info["id"]), _text(info["error"], "red")
                )
                continue
            table.add_row(
                _text(name),
                _text(info["id"]),
                _text(info["title"]),
                *(
                    _text("yes", "green") if info[key] else _text("no", "red")
                    for key in ("is_admin", "can_delete_messages", "can_read_messages")
                ),
            )
        if result["chats"]:
            console.print(table)
        for warning in result["warnings"]:
            console.print(Text.assemble(_text("WARN", "yellow"), " ", _text(warning)))
        for problem in result["problems"]:
            console.print(Text.assemble(_text("FAIL", "bold red"), " ", _text(problem)))
        if not result["problems"]:
            console.print(_text("All checks passed.", "green"))
    if result["problems"]:
        raise typer.Exit(EXIT_FAILURE)


def _bridge_running(config: Config) -> bool:
    """Return True if the status file says the bridge is running."""
    return quick_health(status_path(config)).checks[0].ok


@telegram_app.command("chats")
@handle_errors
def telegram_chats(
    ctx: typer.Context,
    json_output: Annotated[bool, typer.Option("--json", help="Output JSON.")] = False,
    force: Annotated[
        bool,
        typer.Option(
            "--force",
            help="List chats even if the status file says the bridge runs"
            " (e.g. for up to 120 s after a crash). The running bridge's polling"
            " then gets a conflict and may be delayed by up to 60 s.",
        ),
    ] = False,
) -> None:
    """List the chats seen in the bot's pending updates, with their IDs.

    Send a message in the group first, so that the bot gets an update from
    it. Telegram keeps pending updates for 24 hours; only the first 100
    pending updates are read. Pending updates are not confirmed, so the
    bridge still forwards them later.

    While the bridge runs, this command refuses to run without --force:
    Telegram allows only one consumer of updates. The bridge counts as
    running while its status file is fresh, i.e. for up to 120 s after a
    crash. With --force, the bridge's polling gets a conflict and may be
    delayed by up to 60 s.
    """
    config = _load(ctx)
    if _bridge_running(config) and not force:
        raise CliError(
            "the bridge is running; Telegram allows only one consumer of"
            " updates, so the bridge would receive them instead",
            hint="stop the bridge first or use --force",
        )
    chats = _run_async(make_telegram_side(config).recent_chats())
    if json_output:
        _print_json(chats)
        return
    console = _out()
    if not chats:
        console.print(
            _text(
                "No chats found. Add the bot to the group, send a message in the"
                " group and run this command again (within 24 hours)."
            )
        )
        return
    table = Table(title="Chats in pending updates")
    for column in ("Chat ID", "Type", "Title"):
        table.add_column(column, overflow="fold")
    for chat in chats:
        table.add_row(
            _text(chat["id"]), _text(chat["type"]), _text(chat.get("title") or "")
        )
    console.print(table)
    console.print(
        _text(
            "Missing a group? Send a message in it and run this command again.",
            "dim",
        )
    )


### signal


def _from_stdin(value: str | None, what: str) -> str | None:
    """Return `value`, or one line read from stdin if `value` is "-".

    Reading secrets from stdin (or a prompt) keeps them out of the shell
    history and the process list.
    """
    if value != "-":
        return value
    line = sys.stdin.readline().strip()
    if not line:
        raise typer.BadParameter(f"no {what} on stdin", param_hint=what)
    return line


def _print_challenge_help() -> None:
    """Explain how to solve a rate limit challenge (PROOF_REQUIRED)."""
    console = _out()
    console.print(
        _text("Signal asks for a rate limit challenge (PROOF_REQUIRED):", "bold")
    )
    for line in (
        "1. Find the challenge token in the bridge log (the send error"
        " mentions PROOF_REQUIRED and the token).",
        f"2. Open {CHALLENGE_URL} in a browser and solve the captcha.",
        "3. Copy the link address of the 'Open Signal' link ('signalcaptcha://...').",
        f"4. Run: {cli_command('signal challenge')} TOKEN 'signalcaptcha://...'"
        " (or pass - and paste the captcha on stdin).",
    ):
        console.print(_text(line))


def _print_captcha_help(number: str) -> None:
    """Explain how to solve the registration captcha."""
    console = _out()
    console.print(_text("Signal requires a captcha for the registration:", "bold"))
    for line in (
        f"1. Open {CAPTCHA_URL} in a browser and solve the captcha.",
        "2. The page then shows an 'Open Signal' link starting with"
        " 'signalcaptcha://'; copy its link address.",
        f"3. Within a few minutes, run: {cli_command('signal register')} {number}"
        " --captcha 'signalcaptcha://...'",
    ):
        console.print(_text(line))


@signal_app.command("register")
@handle_errors
def signal_register(
    ctx: typer.Context,
    number: Annotated[
        str,
        typer.Argument(
            help="Phone number (international format).", callback=_phone_number
        ),
    ],
    captcha: Annotated[
        str | None,
        typer.Option(
            help="Captcha token (signalcaptcha://...); '-' reads it from stdin."
        ),
    ] = None,
    voice: Annotated[
        bool, typer.Option("--voice", help="Get the code by voice call instead of SMS.")
    ] = False,
) -> None:
    """Register the Signal account (step 1: request a verification code).

    Exit code 5 if Signal requires a captcha; the instructions are printed.
    """
    config = _load(ctx)
    captcha = _from_stdin(captcha, "captcha")
    if number != config.signal.account:
        _warn(f"{number} differs from the configured account {config.signal.account}")

    async def register() -> None:
        """Request the verification code."""
        async with _signal_side(config) as side:
            await side.register(number, captcha=captcha, voice=voice)

    try:
        _run_async(register())
    except SignalRpcError as error:
        if "captcha" not in str(error).lower():
            raise
        _print_captcha_help(number)
        raise typer.Exit(EXIT_REJECTED) from None
    method = "voice call" if voice else "SMS"
    _out().print(_text(f"Verification code requested via {method}.", "green"))
    _out().print(_text(f"Next: {cli_command('signal verify')} {number} CODE"))


@signal_app.command("verify")
@handle_errors
def signal_verify(
    ctx: typer.Context,
    number: Annotated[
        str,
        typer.Argument(
            help="Phone number (international format).", callback=_phone_number
        ),
    ],
    code: Annotated[
        str,
        typer.Argument(help="Verification code from SMS or call; '-' reads stdin."),
    ],
    pin: Annotated[
        str | None,
        typer.Option(
            help="PIN of the registration lock, only needed if the number still"
            " has one from an earlier registration. Better leave it out: it is"
            " then prompted without echo when Signal asks for it."
        ),
    ] = None,
) -> None:
    """Register the Signal account (step 2: verify the code).

    A new number needs no PIN. If the number still has a registration lock
    from an earlier registration, Signal rejects the code without the PIN
    of that lock; the PIN is then prompted (hidden) and the code is sent
    again. Without a terminal (e.g. in scripts), pass --pin instead.
    Use '-' as CODE to read the code from stdin.
    """
    config = _load(ctx)
    code = _from_stdin(code, "CODE")

    async def verify(pin: str | None) -> None:
        """Send the verification code."""
        async with _signal_side(config) as side:
            await side.verify(number, code, pin=pin)

    locked: bool | None
    try:
        _run_async(verify(pin))
        pin_locked = False
    except SignalRpcError as error:
        if pin is not None or not _is_pin_locked(error):
            raise
        pin_locked = True
    if pin_locked:
        if not _stdin_is_tty():
            raise CliError(
                "the number has a registration lock from an earlier registration",
                hint="run the command again in a terminal to enter the PIN,"
                " or pass --pin",
                exit_code=EXIT_REJECTED,
            )
        _out().print(
            _text(
                "The number has a registration lock from an earlier registration;"
                " enter the PIN set back then."
            )
        )
        _run_async(verify(typer.prompt("Signal PIN", hide_input=True)))
        locked = True
    else:
        # signal-cli ignores a PIN given for a number without registration lock
        locked = None if pin is not None else False
    _out().print(_text(f"Account {number} registered.", "green"))
    profile = f"a profile name (`{cli_command('signal set-profile --name NAME')}`)"
    set_pin = f"`{cli_command('signal set-pin')}`"
    if locked:
        _out().print(_text("The registration lock with your PIN stays in place."))
        _out().print(_text(f"Next: set {profile}."))
    elif locked is None:
        _out().print(
            _text(
                f"Next: set {profile}, and a PIN ({set_pin}) unless the number had"
                " a registration lock with the PIN you passed (signal-cli ignores"
                " the PIN otherwise)."
            )
        )
    else:
        _out().print(_text(f"Next: set a PIN ({set_pin}) and {profile}."))


def _is_pin_locked(error: SignalRpcError) -> bool:
    """Return True if `error` says the number is locked with a PIN."""
    return "locked with a pin" in error.rpc_message.lower()


@signal_app.command("challenge")
@handle_errors
def signal_challenge(
    ctx: typer.Context,
    challenge: Annotated[
        str | None,
        typer.Argument(
            help="Challenge token from the PROOF_REQUIRED error; prompted if"
            " omitted (recommended), '-' reads it from stdin."
        ),
    ] = None,
    captcha: Annotated[
        str | None,
        typer.Argument(
            help="Captcha (signalcaptcha://...); prompted if omitted"
            " (recommended), '-' reads it from stdin."
        ),
    ] = None,
) -> None:
    """Solve a rate limit challenge (PROOF_REQUIRED) for the account.

    Missing values are prompted after printing the instructions. Exit
    code 5 if signal-cli rejects the challenge.
    """
    if challenge is None or captcha is None:
        _print_challenge_help()
    config = _load(ctx)
    challenge = _from_stdin(challenge, "TOKEN")
    if challenge is None:
        challenge = typer.prompt("Challenge token").strip()
    captcha = _from_stdin(captcha, "CAPTCHA")
    if captcha is None:
        captcha = typer.prompt("Captcha (signalcaptcha://...)").strip()
    try:
        _run_async(
            _signal_call(
                config, "submitRateLimitChallenge", challenge=challenge, captcha=captcha
            )
        )
    except (SignalRpcError, CliError) as error:
        _print_challenge_help()
        _fail(error)
    _out().print(_text("Challenge accepted; sending should work again.", "green"))


def _group_link(value: str) -> str:
    """Typer callback: check a Signal group invite link (stripped)."""
    value = value.strip()
    if any(char.isspace() for char in value):
        raise typer.BadParameter("group links must not contain whitespace")
    if not value.startswith(GROUP_LINK_PREFIX):
        raise typer.BadParameter(f"group links start with {GROUP_LINK_PREFIX}")
    return value


@signal_app.command("join")
@handle_errors
def signal_join(
    ctx: typer.Context,
    link: Annotated[
        str,
        typer.Argument(
            help="Group invite link (https://signal.group/#...).", callback=_group_link
        ),
    ],
) -> None:
    """Join a Signal group with the bridge account via an invite link."""
    config = _load(ctx)
    result = _run_async(_signal_call(config, "joinGroup", uri=link))
    group_id = result.get("groupId") if isinstance(result, dict) else None
    if group_id:
        _out().print(_text(f"Joined group {group_id}", "green"))
    else:
        _out().print(
            _text("Join requested (an admin may need to approve it).", "green")
        )
    _out().print(_text(f"See `{cli_command('signal groups')}` for the group IDs."))


async def _signal_call(config: Config, method: str, **params: Any) -> Any:
    """Call `method` on the configured account via JSON-RPC."""
    async with _signal_side(config) as side:
        client = await _rpc(side)
        try:
            return await client.call(method, **params)
        except SignalRpcError as error:
            if error.code == _METHOD_NOT_FOUND:
                raise CliError(
                    f"{method} is not supported by this signal-cli version",
                    hint="upgrade signal-cli",
                    exit_code=EXIT_REJECTED,
                ) from None
            raise


@signal_app.command("set-pin")
@handle_errors
def signal_set_pin(
    ctx: typer.Context,
    pin: Annotated[
        str | None,
        typer.Argument(
            help="New PIN (prompted if omitted, which is safer).", show_default=False
        ),
    ] = None,
) -> None:
    """Set the Signal PIN and enable the registration lock."""
    config = _load(ctx)
    if pin is None:
        pin = typer.prompt("New Signal PIN", hide_input=True, confirmation_prompt=True)
    if len(pin) < 4:
        raise typer.BadParameter(
            "the PIN needs at least 4 characters", param_hint="PIN"
        )
    _run_async(_signal_call(config, "setPin", pin=pin))
    _out().print(_text("PIN set, registration lock enabled.", "green"))


@signal_app.command("set-profile")
@handle_errors
def signal_set_profile(
    ctx: typer.Context,
    name: Annotated[str, typer.Option(help="Profile name shown to group members.")],
) -> None:
    """Set the profile name of the Signal account."""
    config = _load(ctx)
    if not name.strip():
        raise typer.BadParameter("the name must not be empty", param_hint="--name")
    _run_async(_signal_call(config, "updateProfile", givenName=name))
    _out().print(_text(f"Profile name set to {name!r}.", "green"))


@signal_app.command("groups")
@handle_errors
def signal_groups(
    ctx: typer.Context,
    json_output: Annotated[bool, typer.Option("--json", help="Output JSON.")] = False,
) -> None:
    """List the Signal groups of the account with their IDs."""
    config = _load(ctx)

    async def groups() -> list[dict]:
        """Fetch the groups."""
        async with _signal_side(config) as side:
            return await side.list_groups()

    rows = [
        {"id": g["id"], "name": g["name"], "members": len(g["members"])}
        for g in _run_async(groups())
    ]
    if json_output:
        _print_json(rows)
        return
    if not rows:
        _out().print(
            _text("No groups found. Add the bridge account to the Signal group first.")
        )
        return
    table = Table(title="Signal groups")
    table.add_column("Group ID", overflow="fold")
    table.add_column("Name", overflow="fold")
    table.add_column("Members", justify="right")
    for row in rows:
        table.add_row(_text(row["id"]), _text(row["name"]), _text(row["members"]))
    _out().print(table)


async def _signal_status(config: Config) -> dict[str, Any]:
    """Collect daemon version and account registration state."""
    async with _signal_side(config) as side:
        client = await _rpc(side)
        version_info = await client.call("version")
        accounts = await client.call("listAccounts")
    numbers = [a["number"] for a in accounts if isinstance(a, dict) and "number" in a]
    version_text = (
        version_info.get("version") if isinstance(version_info, dict) else None
    )
    return {
        "address": f"{config.signal.rpc_host}:{config.signal.rpc_port}",
        "version": version_text,
        "account": config.signal.account,
        "registered": config.signal.account in numbers,
        "accounts": numbers,
    }


@signal_app.command("status")
@handle_errors
def signal_status(
    ctx: typer.Context,
    json_output: Annotated[bool, typer.Option("--json", help="Output JSON.")] = False,
) -> None:
    """Show the signal-cli version and whether the account is registered.

    Exit code 1 if the account is not registered.
    """
    config = _load(ctx)
    result = _run_async(_signal_status(config))
    if json_output:
        _print_json(result)
    else:
        console = _out()
        console.print(_text(f"signal-cli {result['version']} at {result['address']}"))
        if result["registered"]:
            console.print(_text(f"Account {result['account']}: registered", "green"))
        else:
            console.print(
                _text(f"Account {result['account']}: not registered", "bold red")
            )
            console.print(
                _text(f"Run: {cli_command('signal register')} {result['account']}")
            )
    if not result["registered"]:
        raise typer.Exit(EXIT_FAILURE)


### users


def _telegram_user_id(value: str) -> str:
    """Typer callback: check a Telegram user ID (positive integer)."""
    value = value.strip()
    if not value.isdigit() or int(value) <= 0:
        raise typer.BadParameter("Telegram user IDs are positive numbers")
    return str(int(value))


def _signal_user_id(value: str) -> str:
    """Typer callback: check a Signal user ID (UUID or phone number)."""
    value = value.strip()
    if _phone_match(value):
        return value
    try:
        return str(uuid.UUID(value))
    except ValueError:
        raise typer.BadParameter(
            "use the Signal UUID or the phone number (+4915...)"
        ) from None


async def _resolve_signal_uuid(config: Config, number: str) -> str:
    """Return the Signal UUID of `number` via signal-cli `getUserStatus`.

    Raises `CliError` if the number has no Signal account or no UUID.
    """
    result = await _signal_call(config, "getUserStatus", recipient=[number])
    for entry in result if isinstance(result, list) else []:
        if not isinstance(entry, dict):
            continue
        uuid_value = entry.get("uuid")  # null for unregistered numbers
        if entry.get("isRegistered") and isinstance(uuid_value, str) and uuid_value:
            return str(uuid.UUID(uuid_value))
    raise CliError(
        f"{number} has no Signal account (or its UUID is unknown)",
        hint="check the number or pass the Signal UUID instead",
    )


@users_app.command("list")
@handle_errors
def users_list(
    ctx: typer.Context,
    json_output: Annotated[bool, typer.Option("--json", help="Output JSON.")] = False,
) -> None:
    """List known users and the Telegram <-> Signal links."""
    config = _load(ctx)

    async def collect() -> tuple[list, list]:
        """Read users and links from the store."""
        async with _store(config, readonly=True) as store:
            return await store.list_users(), await store.list_links()

    users, links = _run_async(collect())
    if json_output:
        # Phone numbers of other users stay masked, also in JSON
        _print_json(
            {
                "users": [
                    {
                        "platform": str(u.platform),
                        "user_id": _mask(u.user_id),
                        "display_name": _mask(u.display_name),
                        "username": None if u.username is None else _mask(u.username),
                    }
                    for u in users
                ],
                "links": [
                    {
                        "telegram_user_id": t.user_id,
                        "signal_user_id": _mask(s.user_id),
                    }
                    for t, s in links
                ],
            }
        )
        return
    linked = {}
    for tg_user, signal_user in links:
        linked[(Platform.TELEGRAM, tg_user.user_id)] = signal_user
        linked[(Platform.SIGNAL, signal_user.user_id)] = tg_user
    table = Table(title="Known users")
    for column in ("Platform", "User ID", "Name", "Username", "Linked to"):
        table.add_column(column, overflow="fold")
    for user in users:
        other = linked.get((user.platform, user.user_id))
        table.add_row(
            _text(user.platform),
            _text(user.user_id, mask=True),
            _text(user.display_name, mask=True),
            _text(user.username or "", mask=True),
            _text(
                f"{other.display_name} ({other.user_id})" if other else "", mask=True
            ),
        )
    _out().print(table)


@users_app.command("link")
@handle_errors
def users_link(
    ctx: typer.Context,
    telegram_user_id: Annotated[
        str, typer.Argument(help="Telegram user ID.", callback=_telegram_user_id)
    ],
    signal_user_id: Annotated[
        str,
        typer.Argument(help="Signal UUID or phone number.", callback=_signal_user_id),
    ],
) -> None:
    """Link a Telegram user and a Signal user (replaces earlier links).

    Signal users are stored by UUID; phone numbers are resolved via
    signal-cli, so the daemon has to be reachable for them.
    """
    config = _load(ctx)

    async def link() -> str:
        """Resolve a phone number if needed and store the link."""
        signal_uuid = signal_user_id
        if _phone_match(signal_user_id):
            signal_uuid = await _resolve_signal_uuid(config, signal_user_id)
        async with _store(config) as store:
            await store.link_users(telegram_user_id, signal_uuid)
        return signal_uuid

    signal_uuid = _run_async(link())
    _out().print(
        _text(f"Linked Telegram user {telegram_user_id} and {signal_uuid}", "green")
    )


@users_app.command("unlink")
@handle_errors
def users_unlink(
    ctx: typer.Context,
    user_id: Annotated[
        str, typer.Argument(help="Telegram user ID, Signal UUID or phone number.")
    ],
) -> None:
    """Remove the links of a user (on either platform).

    IDs are normalized like for `users link`: Telegram IDs are numbers,
    Signal UUIDs are compared in lower case, phone numbers get resolved.
    """
    config = _load(ctx)
    user_id = user_id.strip()

    async def unlink() -> int:
        """Remove the links; phone numbers are resolved to the UUID first."""
        telegram_id = signal_id = None
        if user_id.isdigit():
            telegram_id = str(int(user_id))
        elif _phone_match(user_id):
            signal_id = await _resolve_signal_uuid(config, user_id)
        else:
            signal_id = _signal_user_id(user_id)
        async with _store(config) as store:
            return await store.unlink_users(
                telegram_user_id=telegram_id, signal_user_id=signal_id
            )

    removed = _run_async(unlink())
    if not removed:
        raise CliError(
            f"no link found for {user_id}", hint=f"see `{cli_command('users list')}`"
        )
    _out().print(_text(f"Removed {removed} link(s)", "green"))


### db


@db_app.command("cleanup")
@handle_errors
def db_cleanup(
    ctx: typer.Context,
    retention_days: Annotated[
        int | None,
        typer.Option(min=2, max=3650, help="Override the configured retention period."),
    ] = None,
) -> None:
    """Delete expired message map entries and processed event IDs."""
    config = _load(ctx)
    days = retention_days or config.bridge.retention_days

    async def purge() -> int:
        """Purge expired rows."""
        async with _store(config) as store:
            return await store.purge_expired(days)

    deleted = _run_async(purge())
    _out().print(_text(f"Deleted {deleted} expired row(s) older than {days} days"))


@db_app.command("stats")
@handle_errors
def db_stats(
    ctx: typer.Context,
    json_output: Annotated[bool, typer.Option("--json", help="Output JSON.")] = False,
) -> None:
    """Show the number of rows per database table."""
    config = _load(ctx)

    async def stats() -> dict[str, int]:
        """Read the stats."""
        async with _store(config, readonly=True) as store:
            return await store.stats()

    result = _run_async(stats())
    if json_output:
        _print_json(result)
    else:
        _print_stats(result)
