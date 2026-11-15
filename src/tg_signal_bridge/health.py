"""Status file and health evaluation for the bridge.

While running, the bridge writes a small JSON status file next to its
database every `STATUS_INTERVAL` seconds. It holds the runtime status of
the bridge (queues, last errors per pair, counters), the store statistics
and a timestamp.

The container health check (`tgsb health --quick`) only evaluates this
file, so it is fast and needs no network access: it fails if the file is
stale or missing, the bridge is not running or the bridge recorded an
unhealthy side. Degraded pairs (a single chat unavailable) only produce
warnings, so that they never make the container unhealthy. The full health
check additionally asks both sides for their health.
"""

import asyncio
import json
import logging
import os
import tempfile
from collections.abc import Iterable
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol

from . import __version__
from .config import Config
from .logs import redact
from .model import BridgeError, Platform, Side

log = logging.getLogger(__name__)

#: Name of the status file, placed in the database directory
STATUS_FILE = "status.json"
#: Seconds between two status file updates
STATUS_INTERVAL = 30.0
#: Status files older than this (in seconds) are considered stale
STATUS_MAX_AGE = 120.0
#: File mode of the status file (holds pair names and error messages)
STATUS_FILE_MODE = 0o600
#: Seconds to wait for the health check of a side
SIDE_CHECK_TIMEOUT = 15.0

# Keys every status file must have
_REQUIRED_KEYS = ("updated_at", "bridge")
# Keys of the bridge status (`Bridge.status()`)
_BRIDGE_KEYS = ("running", "sides", "queues", "pairs", "counters")
# Keys of a degraded pair entry
_DEGRADED_KEYS = ("reason", "since", "direction")


class StatusFileError(BridgeError):
    """The status file is missing or cannot be used."""


class StatusSource(Protocol):
    """Object providing the runtime status, e.g. a `Bridge`."""

    def status(self) -> dict:
        """Return the runtime status."""


class StatsSource(Protocol):
    """Object providing store statistics, e.g. a `Store`."""

    async def stats(self) -> dict[str, int]:
        """Return the number of rows per table."""


@dataclass(frozen=True, slots=True)
class CheckResult:
    """Result of a single health check."""

    # Name of the check, e.g. "status", "telegram" or "signal"
    name: str
    # True if the check passed
    ok: bool
    # Human readable details
    detail: str = ""
    # True if the check failed only because a result is not available yet
    # (e.g. a side not checked since the start); the CLI exits with 4
    pending: bool = False


### Status file


def status_path(config: Config) -> Path:
    """Return the status file path: next to the database file."""
    return config.bridge.database.parent / STATUS_FILE


def build_status(
    bridge_status: dict,
    store_stats: dict[str, int] | None,
    *,
    started_at: datetime | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Return the status file content.

    Args:
        bridge_status: result of `Bridge.status()`
        store_stats: result of `Store.stats()`, None if not available
        started_at: start time of the bridge process; a `started_at` in
            `bridge_status` takes precedence
        now: timestamp to record; defaults to the current time
    """
    if now is None:
        now = datetime.now(UTC)
    # "started_at" is optional in the bridge status
    started = bridge_status.get("started_at")
    if started is None and started_at is not None:
        started = started_at.isoformat()
    return {
        "updated_at": now.isoformat(),
        "started_at": started,
        "version": __version__,
        "pid": os.getpid(),
        "bridge": bridge_status,
        "store": store_stats,
    }


def write_status(path: Path, status: dict[str, Any]) -> None:
    """Write `status` to `path` atomically (mode `STATUS_FILE_MODE`).

    The parent directory gets created if needed.
    """
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        dir=path.parent, prefix=f".{path.name}.", suffix=".tmp"
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as file:
            # Same redaction as the logs: no tokens, masked phone numbers
            file.write(redact(json.dumps(status, indent=2, sort_keys=True)))
            file.write("\n")
        os.chmod(tmp_path, STATUS_FILE_MODE)
        os.replace(tmp_path, path)
    except BaseException:
        # Remove the temp file, then let the error propagate
        tmp_path.unlink(missing_ok=True)
        raise


def _is_dict_of_dicts(value: Any) -> bool:
    """Return True if `value` maps strings to dicts."""
    return isinstance(value, dict) and all(
        isinstance(k, str) and isinstance(v, dict) for k, v in value.items()
    )


def _optional_str(value: Any) -> bool:
    """Return True if `value` is a string or None."""
    return value is None or isinstance(value, str)


def _pair_problem(name: str, pair: dict) -> str:
    """Return a problem with the status entry of pair `name`, or ""."""
    for key in ("last_error", "last_error_at", "degraded"):
        if key not in pair:
            return f"pair {name}: missing {key}"
    if not _optional_str(pair["last_error"]) or not _optional_str(
        pair["last_error_at"]
    ):
        return f"pair {name}: last_error must be a string or null"
    degraded = pair["degraded"]
    if degraded is not None and not (
        isinstance(degraded, dict)
        and all(isinstance(degraded.get(k), str) for k in _DEGRADED_KEYS)
    ):
        return f"pair {name}: degraded must be null or {{{', '.join(_DEGRADED_KEYS)}}}"
    return ""


def _status_problem(status: Any) -> str:
    """Return the first structural problem of a status file's content, or ""."""
    if not isinstance(status, dict):
        return "not a JSON object"
    missing = [key for key in _REQUIRED_KEYS if key not in status]
    if missing:
        return f"missing {', '.join(missing)}"
    if not isinstance(status["updated_at"], str):
        return "updated_at must be a string"
    if not _optional_str(status.get("started_at")):  # optional key
        return "started_at must be a string or null"
    if status.get("store") is not None and not isinstance(status["store"], dict):
        return "store must be an object or null"
    bridge = status["bridge"]
    if not isinstance(bridge, dict):
        return "bridge must be an object"
    missing = [key for key in _BRIDGE_KEYS if key not in bridge]
    if missing:
        return f"bridge misses {', '.join(missing)}"
    if not isinstance(bridge["running"], bool):
        return "bridge.running must be a boolean"
    if not _is_dict_of_dicts(bridge["sides"]):
        return "bridge.sides must map side names to objects"
    for name, side in bridge["sides"].items():
        if "ok" not in side or side["ok"] not in (True, False, None):
            return f"side {name}: ok must be true, false or null"
        if not _optional_str(side.get("detail")):
            return f"side {name}: detail must be a string"
        if not _optional_str(side.get("checked_at")):  # optional key
            return f"side {name}: checked_at must be a string or null"
    for key in ("queues", "counters"):
        value = bridge[key]
        if not isinstance(value, dict) or not all(
            isinstance(v, int) and not isinstance(v, bool) for v in value.values()
        ):
            return f"bridge.{key} must map names to numbers"
    if not _is_dict_of_dicts(bridge["pairs"]):
        return "bridge.pairs must map pair names to objects"
    for name, pair in bridge["pairs"].items():
        problem = _pair_problem(name, pair)
        if problem:
            return problem
    return ""


def read_status(path: Path) -> dict[str, Any]:
    """Read and return the status file at `path`.

    Raises `StatusFileError` if the file is missing, unreadable or does
    not look like a status file.
    """
    path = Path(path)
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        raise StatusFileError(f"status file not found: {path}") from None
    except (OSError, UnicodeDecodeError) as error:
        raise StatusFileError(f"cannot read status file {path}: {error}") from None
    try:
        status = json.loads(text)
    except json.JSONDecodeError as error:
        raise StatusFileError(f"invalid status file {path}: {error}") from None
    if not isinstance(status, dict):
        raise StatusFileError(f"invalid status file {path}: not a JSON object")
    problem = _status_problem(status)
    if problem:
        raise StatusFileError(f"invalid status file {path}: {problem}")
    return status


def status_age(status: dict[str, Any], *, now: datetime | None = None) -> float:
    """Return the age of `status` in seconds (negative if in the future).

    Raises `StatusFileError` if the timestamp is invalid.
    """
    if now is None:
        now = datetime.now(UTC)
    value = status["updated_at"]
    try:
        updated = datetime.fromisoformat(value)
    except TypeError, ValueError:
        raise StatusFileError(f"invalid status timestamp {value!r}") from None
    if updated.tzinfo is None:
        raise StatusFileError(f"status timestamp {value!r} has no time zone")
    return (now - updated).total_seconds()


### Health checks


@dataclass(slots=True)
class HealthReport:
    """Results of several health checks plus warnings.

    Warnings (e.g. degraded pairs) do not make the report unhealthy: the
    bridge still runs and forwards for the other pairs.
    """

    # Individual check results (default: [], set in the constructor)
    checks: list[CheckResult] = field(default_factory=list)
    # Warnings which do not fail the health check (default: [])
    warnings: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        """True if all checks passed."""
        return all(check.ok for check in self.checks)

    @property
    def pending(self) -> bool:
        """True if the report failed only because of pending checks."""
        failed = [check for check in self.checks if not check.ok]
        return bool(failed) and all(check.pending for check in failed)

    @property
    def degraded(self) -> bool:
        """True if all checks passed but there are warnings."""
        return self.ok and bool(self.warnings)

    def to_dict(self) -> dict[str, Any]:
        """Return the report as JSON serializable dict."""
        return {
            "ok": self.ok,
            "degraded": self.degraded,
            "pending": self.pending,
            "checks": [asdict(check) for check in self.checks],
            "warnings": list(self.warnings),
        }


def _status_result(
    status: dict[str, Any], *, max_age: float, now: datetime | None
) -> CheckResult:
    """Check freshness and running state of a status file's content."""
    try:
        age = status_age(status, now=now)
    except StatusFileError as error:
        return CheckResult("status", False, str(error))
    if abs(age) > max_age:
        return CheckResult(
            "status",
            False,
            f"status file is stale ({age:.0f} s old, max {max_age:.0f} s)",
        )
    if status["bridge"]["running"] is not True:
        return CheckResult("status", False, "bridge is not running")
    return CheckResult("status", True, f"bridge running, status {age:.0f} s old")


def check_status_file(
    path: Path,
    *,
    max_age: float = STATUS_MAX_AGE,
    now: datetime | None = None,
) -> CheckResult:
    """Check that the status file is fresh and the bridge is running.

    Never raises for status file problems; they are reported in the
    result. Timestamps more than `max_age` in the future count as stale,
    too (clock problems).
    """
    try:
        status = read_status(path)
    except StatusFileError as error:
        return CheckResult("status", False, str(error))
    return _status_result(status, max_age=max_age, now=now)


def side_results(status: dict[str, Any]) -> list[CheckResult]:
    """Return the side health recorded by the bridge in a validated status.

    Sides not checked yet (`ok` is None) pass.
    """
    results = []
    for name, health in sorted(status["bridge"]["sides"].items()):
        ok = health["ok"]
        detail = health.get("detail") or ""  # detail is informational only
        if ok is None:
            results.append(CheckResult(name, True, detail or "not checked yet"))
        else:
            results.append(CheckResult(name, ok, detail))
    return results


def degraded_warnings(status: dict[str, Any]) -> list[str]:
    """Return a warning for each degraded pair in a validated status."""
    warnings = []
    for name, state in sorted(status["bridge"]["pairs"].items()):
        degraded = state["degraded"]
        if degraded is not None:
            warnings.append(
                f"pair {name} degraded ({degraded['direction']})"
                f" since {degraded['since']}: {degraded['reason']}"
            )
    return warnings


def _timestamp(value: str | None) -> datetime | None:
    """Parse an ISO timestamp with time zone; None if missing or invalid."""
    if value is None:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else None


def _started_result(status: dict[str, Any], started_after: datetime) -> CheckResult:
    """Check that the bridge process started after `started_after`."""
    started = _timestamp(status.get("started_at"))  # optional key
    if started is None or started <= started_after:
        return CheckResult(
            "started",
            False,
            f"status file is from a bridge started at {status.get('started_at')},"
            f" not after {started_after.isoformat()}",
            pending=True,
        )
    return CheckResult("started", True, f"bridge started at {started.isoformat()}")


def _side_checked_result(status: dict[str, Any], side_name: str) -> CheckResult:
    """Check that `side_name` was checked healthy since the bridge start."""
    side = status["bridge"]["sides"].get(side_name)  # may be missing
    if side is not None and side["ok"] is False:
        return CheckResult(side_name, False, side.get("detail") or "side down")
    started = _timestamp(status.get("started_at"))
    checked = None if side is None else _timestamp(side.get("checked_at"))
    if (
        side is None
        or side["ok"] is not True
        or checked is None
        or (started is not None and checked <= started)
    ):
        return CheckResult(
            side_name, False, "not yet checked since the bridge start", pending=True
        )
    return CheckResult(side_name, True, side.get("detail") or "ok")


def quick_health(
    path: Path,
    *,
    max_age: float = STATUS_MAX_AGE,
    only: Platform | str | None = None,
    started_after: datetime | None = None,
    now: datetime | None = None,
) -> HealthReport:
    """Evaluate the status file only (fast, no network access).

    Fails if the status file is missing, invalid or stale, the bridge is
    not running or the status file records an unhealthy side. Sides not
    checked yet pass, and degraded pairs only give warnings.

    With `only` (a platform name), only the freshness and that side are
    checked, strictly: the side must have been checked healthy after the
    bridge start; otherwise the check is pending. Other sides and
    degraded pairs are ignored.

    With `started_after`, `started_at` is checked first: a missing,
    unreadable or stale status file, a stopped bridge or a bridge started
    at or before `started_after` (e.g. the previous container) are all
    pending, never failures. Only a fresh status of a newer process can
    pass or fail the side checks.
    """
    side_name = None if only is None else str(Platform(only))
    # With started_after, everything before a fresh status of a newer
    # process is pending, never a failure: the upgrade script must not
    # roll back a healthy upgrade because the new bridge is still starting
    pending = started_after is not None
    try:
        status = read_status(path)
    except StatusFileError as error:
        return HealthReport([CheckResult("status", False, str(error), pending)])
    if started_after is not None:
        started = _started_result(status, started_after)
        if not started.ok:
            return HealthReport([started])
    result = _status_result(status, max_age=max_age, now=now)
    if pending and not result.ok:
        result = CheckResult(result.name, False, result.detail, pending=True)
    report = HealthReport([result])
    if not report.ok:
        return report
    if started_after is not None:
        report.checks.append(started)
    if side_name is None:
        report.checks.extend(side_results(status))
        report.warnings.extend(degraded_warnings(status))
    else:
        report.checks.append(_side_checked_result(status, side_name))
    return report


async def full_health(
    path: Path,
    sides: Iterable[Side],
    *,
    max_age: float = STATUS_MAX_AGE,
    timeout: float = SIDE_CHECK_TIMEOUT,
) -> HealthReport:
    """Evaluate the status file and check both sides live.

    The live side checks replace the side health recorded in the status
    file.
    """
    report = HealthReport()
    try:
        status = read_status(path)
    except StatusFileError as error:
        status = None
        report.checks.append(CheckResult("status", False, str(error)))
    if status is not None:
        report.checks.append(_status_result(status, max_age=max_age, now=None))
        report.warnings.extend(degraded_warnings(status))
    for side in sides:
        report.checks.append(await check_side(side, timeout=timeout))
    return report


async def check_side(side: Side, *, timeout: float = SIDE_CHECK_TIMEOUT) -> CheckResult:
    """Run the health check of `side` and return the result.

    Bridge errors (e.g. connection problems) and timeouts become failed
    results.
    """
    name = str(side.platform)
    try:
        health = await asyncio.wait_for(side.health(), timeout)
    except BridgeError as error:
        return CheckResult(name, False, str(error))
    except TimeoutError:
        return CheckResult(name, False, f"health check timed out after {timeout} s")
    return CheckResult(name, health.ok, health.detail)


### Heartbeat


async def write_current_status(
    path: Path,
    bridge: StatusSource,
    store: StatsSource | None,
    *,
    started_at: datetime | None = None,
) -> None:
    """Write the current status of `bridge` and `store` to `path`."""
    stats = None if store is None else await store.stats()
    write_status(path, build_status(bridge.status(), stats, started_at=started_at))


async def status_heartbeat(
    path: Path,
    bridge: StatusSource,
    store: StatsSource | None,
    *,
    interval: float = STATUS_INTERVAL,
    started_at: datetime | None = None,
) -> None:
    """Write the status file at once and then every `interval` seconds.

    Runs until cancelled. Write errors are logged and retried with the
    next update, so that a full disk does not stop the bridge; the health
    check then reports the stale status.
    """
    while True:
        try:
            await write_current_status(path, bridge, store, started_at=started_at)
        except (OSError, BridgeError) as error:
            log.error("Cannot write status file %s: %s", path, error)
        await asyncio.sleep(interval)
