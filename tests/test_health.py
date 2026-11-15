"""Tests for the status file and health evaluation helpers."""

import asyncio
import json
import os
import stat
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fakes.fake_side import FakeSide

from tg_signal_bridge import __version__
from tg_signal_bridge.config import Config
from tg_signal_bridge.health import (
    STATUS_MAX_AGE,
    CheckResult,
    StatusFileError,
    build_status,
    check_side,
    check_status_file,
    degraded_warnings,
    full_health,
    quick_health,
    read_status,
    status_age,
    status_heartbeat,
    status_path,
    write_status,
)
from tg_signal_bridge.model import HealthStatus, Platform, TransientError

NOW = datetime(2026, 11, 15, 12, 0, 0, tzinfo=UTC)


def make_config(tmp_path: Path) -> Config:
    """Return a minimal config using `tmp_path` as data dir."""
    return Config.model_validate(
        {
            "bridge": {
                "database": str(tmp_path / "data" / "bridge.sqlite3"),
                "media_dir": str(tmp_path / "data" / "media"),
            },
            "signal": {"account": "+4915100000001"},
        }
    )


BRIDGE_STATUS = {
    "running": True,
    "sides": {
        "telegram": {"ok": True, "detail": "@bot", "checked_at": None},
        "signal": {"ok": None, "detail": "not checked yet", "checked_at": None},
    },
    "queues": {"family:telegram->signal": 2},
    "pairs": {"family": {"last_error": None, "last_error_at": None, "degraded": None}},
    "counters": {"forwarded": 5},
}


### Status file


def test_status_path(tmp_path):
    """The status file lives next to the database."""
    config = make_config(tmp_path)
    assert status_path(config) == tmp_path / "data" / "status.json"


def test_build_status():
    """The status combines bridge status, store stats and metadata."""
    status = build_status(BRIDGE_STATUS, {"message_map": 3}, now=NOW)
    assert status["updated_at"] == NOW.isoformat()
    assert status["version"] == __version__
    assert status["pid"] == os.getpid()
    assert status["bridge"] == BRIDGE_STATUS
    assert status["store"] == {"message_map": 3}


def test_write_and_read_status(tmp_path):
    """A written status can be read back; the file is not world readable."""
    path = tmp_path / "sub" / "status.json"
    status = build_status(BRIDGE_STATUS, None, now=NOW)
    write_status(path, status)
    assert read_status(path) == status
    mode = stat.S_IMODE(path.stat().st_mode)
    assert mode & 0o077 == 0
    # no temp files left behind
    assert [p.name for p in path.parent.iterdir()] == ["status.json"]


def test_read_status_missing(tmp_path):
    """A missing status file raises StatusFileError."""
    with pytest.raises(StatusFileError, match="not found"):
        read_status(tmp_path / "status.json")


@pytest.mark.parametrize("content", ["{no json", "[1, 2]", '{"bridge": {}}'])
def test_read_status_invalid(tmp_path, content):
    """Broken or incomplete status files raise StatusFileError."""
    path = tmp_path / "status.json"
    path.write_text(content)
    with pytest.raises(StatusFileError):
        read_status(path)


def _with(**changes) -> dict:
    """Return a status with changed bridge entries (None removes a key)."""
    bridge = dict(BRIDGE_STATUS)
    for key, value in changes.items():
        if value is None:
            del bridge[key]
        else:
            bridge[key] = value
    return build_status(bridge, None, now=NOW)


@pytest.mark.parametrize(
    "status",
    [
        _with(running="yes"),
        _with(sides=None),
        _with(sides=[]),
        _with(sides={"signal": {"ok": "yes", "detail": ""}}),
        _with(sides={"signal": {"detail": ""}}),
        _with(queues={"x": "many"}),
        _with(pairs={"family": "broken"}),
        _with(pairs={"family": {"last_error": None, "last_error_at": None}}),
        _with(pairs={"f": {"last_error": 1, "last_error_at": None, "degraded": None}}),
        _with(
            pairs={"f": {"last_error": None, "last_error_at": None, "degraded": "x"}}
        ),
        _with(pairs={"f": {"last_error": None, "last_error_at": None, "degraded": {}}}),
        _with(counters=None),
        _with(sides={"signal": {"ok": True, "detail": "", "checked_at": 5}}),
        dict(build_status(BRIDGE_STATUS, None, now=NOW), started_at=5),
        dict(build_status(BRIDGE_STATUS, None, now=NOW), updated_at=5),
        dict(build_status(BRIDGE_STATUS, None, now=NOW), store=[1]),
    ],
)
def test_read_status_wrong_types(tmp_path, status):
    """Status files with wrong types are invalid (no TypeError/KeyError)."""
    path = tmp_path / "status.json"
    write_status(path, status)
    with pytest.raises(StatusFileError, match="invalid status file"):
        read_status(path)
    report = quick_health(path, now=NOW)
    assert not report.ok
    assert "invalid status file" in report.checks[0].detail


def test_status_age():
    """The age is computed from updated_at."""
    status = build_status(BRIDGE_STATUS, None, now=NOW)
    assert status_age(status, now=NOW + timedelta(seconds=42)) == 42.0


def test_status_age_invalid_timestamp():
    """An invalid timestamp raises StatusFileError."""
    status = build_status(BRIDGE_STATUS, None, now=NOW)
    status["updated_at"] = "yesterday"
    with pytest.raises(StatusFileError):
        status_age(status, now=NOW)


def test_status_age_naive_timestamp():
    """A timestamp without time zone is rejected."""
    status = build_status(BRIDGE_STATUS, None, now=NOW)
    status["updated_at"] = "2026-11-15T12:00:00"
    with pytest.raises(StatusFileError):
        status_age(status, now=NOW)


### Quick check


def test_check_status_file_fresh(tmp_path):
    """A fresh status of a running bridge is healthy."""
    path = tmp_path / "status.json"
    write_status(path, build_status(BRIDGE_STATUS, None, now=NOW))
    result = check_status_file(path, now=NOW + timedelta(seconds=10))
    assert result.ok
    assert result.name == "status"
    assert "10 s" in result.detail


def test_check_status_file_stale(tmp_path):
    """A status older than the max age is unhealthy."""
    path = tmp_path / "status.json"
    write_status(path, build_status(BRIDGE_STATUS, None, now=NOW))
    later = NOW + timedelta(seconds=STATUS_MAX_AGE + 1)
    result = check_status_file(path, now=later)
    assert not result.ok
    assert "stale" in result.detail


def test_check_status_file_custom_max_age(tmp_path):
    """The max age can be configured."""
    path = tmp_path / "status.json"
    write_status(path, build_status(BRIDGE_STATUS, None, now=NOW))
    result = check_status_file(path, max_age=5, now=NOW + timedelta(seconds=6))
    assert not result.ok


def test_check_status_file_not_running(tmp_path):
    """A status written on shutdown (running false) is unhealthy."""
    path = tmp_path / "status.json"
    stopped = dict(BRIDGE_STATUS, running=False)
    write_status(path, build_status(stopped, None, now=NOW))
    result = check_status_file(path, now=NOW)
    assert not result.ok
    assert "not running" in result.detail


def test_check_status_file_missing(tmp_path):
    """A missing status file is unhealthy, not an exception."""
    result = check_status_file(tmp_path / "status.json", now=NOW)
    assert not result.ok
    assert "not found" in result.detail


def test_check_status_file_future_timestamp(tmp_path):
    """Timestamps far in the future (clock problems) are unhealthy."""
    path = tmp_path / "status.json"
    write_status(path, build_status(BRIDGE_STATUS, None, now=NOW))
    result = check_status_file(path, now=NOW - timedelta(seconds=STATUS_MAX_AGE + 1))
    assert not result.ok


### Side checks


async def test_check_side_ok():
    """A healthy side gives an ok result."""
    side = FakeSide(Platform.SIGNAL)
    side.started = True
    result = await check_side(side)
    assert result == CheckResult("signal", True, "fake")


class BrokenSide(FakeSide):
    """Side whose health check reports a problem or raises."""

    error: Exception | None = None

    async def health(self) -> HealthStatus:
        """Report unhealthy or raise the configured error."""
        if self.error is not None:
            raise self.error
        return HealthStatus(self.platform, False, "token rejected")


async def test_check_side_unhealthy():
    """An unhealthy side gives a failed result with its detail."""
    result = await check_side(BrokenSide(Platform.TELEGRAM))
    assert result == CheckResult("telegram", False, "token rejected")


async def test_check_side_transient_error():
    """Bridge errors raised by the health check become failed results."""
    side = BrokenSide(Platform.SIGNAL)
    side.error = TransientError("connection refused")
    result = await check_side(side)
    assert not result.ok
    assert "connection refused" in result.detail


async def test_check_side_timeout():
    """A hanging health check fails after the timeout."""

    class HangingSide(FakeSide):
        async def health(self) -> HealthStatus:
            await asyncio.sleep(10)

    result = await check_side(HangingSide(Platform.SIGNAL), timeout=0.01)
    assert not result.ok
    assert "timed out" in result.detail


### Health reports

DEGRADED = {
    "reason": "chat not found",
    "since": "2026-11-15T11:00:00+00:00",
    "direction": "signal->telegram",
}


STARTED = NOW - timedelta(minutes=1)


def degraded_status(**sides: bool | None) -> dict:
    """Return a bridge status with one degraded pair and the given sides.

    Sides with a result were checked at NOW, after the start at STARTED.
    """
    bridge = dict(
        BRIDGE_STATUS,
        sides={
            name: {
                "ok": ok,
                "detail": f"{name} detail",
                "checked_at": None if ok is None else NOW.isoformat(),
            }
            for name, ok in sides.items()
        },
        pairs={
            "family": {"last_error": None, "last_error_at": None, "degraded": None},
            "work": {"last_error": "x", "last_error_at": None, "degraded": DEGRADED},
        },
    )
    return build_status(bridge, None, started_at=STARTED, now=NOW)


def test_degraded_warnings():
    """Each degraded pair gives one warning with its reason."""
    warnings = degraded_warnings(degraded_status())
    assert len(warnings) == 1
    assert "work" in warnings[0]
    assert "chat not found" in warnings[0]
    assert "signal->telegram" in warnings[0]
    assert degraded_warnings(build_status(BRIDGE_STATUS, None, now=NOW)) == []


def test_quick_health_degraded_is_ok(tmp_path):
    """Degraded pairs only warn; the quick health check stays ok."""
    path = tmp_path / "status.json"
    write_status(path, degraded_status(telegram=True, signal=True))
    report = quick_health(path, now=NOW)
    assert report.ok
    assert report.degraded
    assert {c.name for c in report.checks} == {"status", "telegram", "signal"}
    assert report.to_dict()["warnings"] == report.warnings


def test_quick_health_side_down(tmp_path):
    """A side recorded as unhealthy fails the quick health check."""
    path = tmp_path / "status.json"
    write_status(path, degraded_status(telegram=True, signal=False))
    report = quick_health(path, now=NOW)
    assert not report.ok
    assert not report.degraded
    failed = [c for c in report.checks if not c.ok]
    assert failed == [CheckResult("signal", False, "signal detail")]


def test_quick_health_invalid_side_entry(tmp_path):
    """Broken side entries count as failures."""
    path = tmp_path / "status.json"
    bridge = dict(BRIDGE_STATUS, sides={"signal": {"ok": "yes"}})
    status = build_status(bridge, None, now=NOW)
    write_status(path, status)
    assert not quick_health(path, now=NOW).ok


def test_quick_health_side_not_checked_yet(tmp_path):
    """Sides not checked yet (ok None) pass."""
    path = tmp_path / "status.json"
    bridge = dict(BRIDGE_STATUS, sides={"signal": {"ok": None, "detail": "n/a"}})
    write_status(path, build_status(bridge, None, now=NOW))
    report = quick_health(path, now=NOW)
    assert report.ok
    assert report.checks[-1] == CheckResult("signal", True, "n/a")


@pytest.mark.parametrize(
    ("only", "signal_ok", "ok"),
    [("signal", False, False), ("telegram", False, True), ("signal", True, True)],
)
def test_quick_health_only(tmp_path, only, signal_ok, ok):
    """`only` checks freshness and the named side; others are ignored."""
    path = tmp_path / "status.json"
    write_status(path, degraded_status(telegram=True, signal=signal_ok))
    report = quick_health(path, only=only, now=NOW)
    assert report.ok is ok
    assert report.warnings == []
    assert [c.name for c in report.checks] == ["status", only]


def test_build_status_started_at():
    """`started_at` comes from the bridge status or the given start time."""
    status = build_status(BRIDGE_STATUS, None, started_at=STARTED, now=NOW)
    assert status["started_at"] == STARTED.isoformat()
    bridge = dict(BRIDGE_STATUS, started_at="2026-01-01T00:00:00+00:00")
    status = build_status(bridge, None, started_at=STARTED, now=NOW)
    assert status["started_at"] == "2026-01-01T00:00:00+00:00"
    assert build_status(BRIDGE_STATUS, None, now=NOW)["started_at"] is None


@pytest.mark.parametrize("signal_ok", [None, "missing", "old"])
def test_quick_health_only_not_yet_checked(tmp_path, signal_ok):
    """`only` needs a real check after the start; otherwise: pending."""
    path = tmp_path / "status.json"
    if signal_ok == "missing":
        status = degraded_status(telegram=True)
    else:
        status = degraded_status(
            telegram=True, signal=None if signal_ok is None else True
        )
        if signal_ok == "old":
            status["bridge"]["sides"]["signal"]["checked_at"] = (
                STARTED - timedelta(seconds=1)
            ).isoformat()
    write_status(path, status)
    report = quick_health(path, only="signal", now=NOW)
    assert not report.ok
    assert report.pending
    assert "not yet checked" in report.checks[-1].detail
    # plain --quick stays lenient
    assert quick_health(path, now=NOW).ok


def test_quick_health_only_side_down_not_pending(tmp_path):
    """A side reported down is a failure, not pending."""
    path = tmp_path / "status.json"
    write_status(path, degraded_status(telegram=True, signal=False))
    report = quick_health(path, only="signal", now=NOW)
    assert not report.ok
    assert not report.pending


def test_quick_health_degraded_stays_ok_with_only(tmp_path):
    """Degraded pairs never fail --quick, with or without --only."""
    path = tmp_path / "status.json"
    write_status(path, degraded_status(telegram=True, signal=True))
    assert quick_health(path, now=NOW).ok
    assert quick_health(path, only="signal", now=NOW).ok


def test_quick_health_started_after(tmp_path):
    """A status file from before `started_after` is pending."""
    path = tmp_path / "status.json"
    write_status(path, degraded_status(telegram=True, signal=True))
    assert quick_health(path, started_after=STARTED - timedelta(seconds=1), now=NOW).ok
    report = quick_health(path, started_after=STARTED + timedelta(seconds=1), now=NOW)
    assert not report.ok
    assert report.pending
    status = degraded_status(telegram=True, signal=True)
    status["started_at"] = None
    write_status(path, status)
    report = quick_health(path, started_after=STARTED, now=NOW)
    assert report.pending


def test_quick_health_only_stale(tmp_path):
    """`only` still fails for a stale status file."""
    path = tmp_path / "status.json"
    write_status(path, degraded_status(telegram=True, signal=True))
    later = NOW + timedelta(seconds=STATUS_MAX_AGE + 1)
    assert not quick_health(path, only="signal", now=later).ok


def test_quick_health_only_unknown_side(tmp_path):
    """Unknown side names are rejected."""
    with pytest.raises(ValueError):
        quick_health(tmp_path / "status.json", only="matrix")


def test_quick_health_missing(tmp_path):
    """A missing status file fails the quick health check."""
    report = quick_health(tmp_path / "status.json", now=NOW)
    assert not report.ok
    assert report.to_dict()["ok"] is False


async def test_full_health(tmp_path):
    """The full check uses live side checks and reports degraded pairs."""
    path = tmp_path / "status.json"
    status = degraded_status(signal=False)
    status["updated_at"] = datetime.now(UTC).isoformat()
    write_status(path, status)
    telegram = FakeSide(Platform.TELEGRAM)
    signal = FakeSide(Platform.SIGNAL)
    telegram.started = signal.started = True
    report = await full_health(path, [telegram, signal])
    assert report.ok
    assert report.degraded
    assert [c.name for c in report.checks] == ["status", "telegram", "signal"]
    signal.started = False
    report = await full_health(path, [telegram, signal])
    assert not report.ok
    assert not report.degraded


async def test_full_health_no_status(tmp_path):
    """Without a status file, the full check fails but still checks sides."""
    telegram = FakeSide(Platform.TELEGRAM)
    telegram.started = True
    report = await full_health(tmp_path / "status.json", [telegram])
    assert not report.ok
    assert report.checks[1] == CheckResult("telegram", True, "fake")


### Heartbeat


class FakeStore:
    """Store stand-in providing stats()."""

    async def stats(self) -> dict[str, int]:
        """Return fixed stats."""
        return {"message_map": 7}


class FakeBridge:
    """Bridge stand-in providing status()."""

    def status(self) -> dict:
        """Return a fixed status."""
        return BRIDGE_STATUS


async def test_status_heartbeat(tmp_path):
    """The heartbeat writes the status file at once and periodically."""
    path = tmp_path / "status.json"
    task = asyncio.create_task(
        status_heartbeat(path, FakeBridge(), FakeStore(), interval=0.05)
    )
    try:
        for _ in range(100):
            if path.exists():
                break
            await asyncio.sleep(0.01)
        first = read_status(path)
        assert first["bridge"] == BRIDGE_STATUS
        assert first["store"] == {"message_map": 7}
        for _ in range(100):
            await asyncio.sleep(0.02)
            if read_status(path)["updated_at"] != first["updated_at"]:
                break
        else:
            pytest.fail("status file not updated")
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    assert json.loads(path.read_text())["bridge"]["running"] is True


### --started-after: everything before a new fresh start is pending


def _pending(report) -> bool:
    """Return True if the report failed as pending (exit 4)."""
    return not report.ok and report.pending


def test_started_after_previous_final_status(tmp_path):
    """The previous container's final status (running=false) is pending."""
    path = tmp_path / "status.json"
    status = degraded_status(telegram=True, signal=True)
    status["bridge"]["running"] = False
    write_status(path, status)
    after = STARTED + timedelta(seconds=10)
    assert _pending(quick_health(path, started_after=after, now=NOW))
    assert _pending(quick_health(path, only="signal", started_after=after, now=NOW))


def test_started_after_stale_file(tmp_path):
    """A stale status file is pending, even with a new start time."""
    path = tmp_path / "status.json"
    write_status(path, degraded_status(telegram=True, signal=True))
    later = NOW + timedelta(seconds=STATUS_MAX_AGE + 1)
    before = STARTED - timedelta(seconds=10)
    assert _pending(quick_health(path, only="signal", started_after=before, now=later))


@pytest.mark.parametrize("content", [None, "{broken"])
def test_started_after_missing_or_unreadable(tmp_path, content):
    """A missing or unreadable status file is pending."""
    path = tmp_path / "status.json"
    if content is not None:
        path.write_text(content)
    report = quick_health(path, only="signal", started_after=STARTED, now=NOW)
    assert _pending(report)


def test_started_after_equal_start_is_pending(tmp_path):
    """`started_at` must be strictly newer than the given time."""
    path = tmp_path / "status.json"
    write_status(path, degraded_status(telegram=True, signal=True))
    assert _pending(quick_health(path, started_after=STARTED, now=NOW))


@pytest.mark.parametrize(
    ("signal_ok", "ok", "pending"),
    [(None, False, True), (True, True, False), (False, False, False)],
)
def test_started_after_new_start(tmp_path, signal_ok, ok, pending):
    """After a new start: unchecked -> pending, ok -> 0, down -> failure."""
    path = tmp_path / "status.json"
    write_status(path, degraded_status(telegram=True, signal=signal_ok))
    before = STARTED - timedelta(seconds=10)
    report = quick_health(path, only="signal", started_after=before, now=NOW)
    assert report.ok is ok
    assert report.pending is pending


def test_without_started_after_unchanged(tmp_path):
    """Without --started-after, stale and stopped status files fail (1)."""
    path = tmp_path / "status.json"
    status = degraded_status(telegram=True, signal=True)
    status["bridge"]["running"] = False
    write_status(path, status)
    report = quick_health(path, only="signal", now=NOW)
    assert not report.ok and not report.pending
    report = quick_health(tmp_path / "missing.json", now=NOW)
    assert not report.ok and not report.pending
