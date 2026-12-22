"""Tests for the helper CLI (`tgsb`).

The CLI runs its async code via `asyncio.run()`, so the fake signal-cli
daemon runs in a background thread with its own event loop. The Telegram
side uses the fake Bot API via the side's `bot=` parameter.
"""

import asyncio
import json
import logging
import os
import signal
import threading
import tomllib
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fakes.fake_side import FakeSide
from fakes.fake_signal_cli import (
    ACCOUNT,
    ACCOUNT_UUID,
    ALICE_NUMBER,
    ALICE_UUID,
    GROUP_ID,
    METHOD_NOT_FOUND,
    USER_ERROR,
    FakeSignalCli,
)
from fakes.telegram_api import BOT_USER, TOKEN, ApiFailure, FakeBotApi
from typer.testing import CliRunner

from tg_signal_bridge import __version__, cli, logs
from tg_signal_bridge.config import load_config
from tg_signal_bridge.health import build_status, read_status, write_status
from tg_signal_bridge.model import Platform, Sender
from tg_signal_bridge.store import Store
from tg_signal_bridge.telegram_side import TelegramSide

CHAT_ID = -1001234567890
OTHER_GROUP = "WllYV1ZVVFNSUVBPTk1MS0pJSEdGRURDQkEwMTIzNDU="


### Fixtures


class ThreadedSignalCli:
    """Fake signal-cli daemon running in a background event loop."""

    def __init__(self) -> None:
        """Start the loop thread and the fake daemon."""
        self.loop = asyncio.new_event_loop()
        self.thread = threading.Thread(target=self.loop.run_forever, daemon=True)
        self.thread.start()
        self.fake = self.run(self._create())

    async def _create(self) -> FakeSignalCli:
        """Create and start the fake inside the loop."""
        fake = FakeSignalCli(
            groups=[
                {
                    "id": GROUP_ID,
                    "name": "Family",
                    "members": [
                        {"number": ACCOUNT, "uuid": ACCOUNT_UUID},
                        {"number": ALICE_NUMBER, "uuid": ALICE_UUID},
                    ],
                }
            ]
        )
        await fake.start()
        return fake

    def run(self, coro):
        """Run `coro` in the loop thread and return its result."""
        return asyncio.run_coroutine_threadsafe(coro, self.loop).result(5)

    def close(self) -> None:
        """Stop the fake and the loop thread."""
        self.run(self.fake.stop())
        self.loop.call_soon_threadsafe(self.loop.stop)
        self.thread.join(5)
        self.loop.close()


@pytest.fixture
def signal_cli():
    """A fake signal-cli daemon in a background thread."""
    server = ThreadedSignalCli()
    yield server.fake
    server.close()


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    """Do not depend on settings from the environment; reset logging."""
    for name in ("TGSB_CONFIG", "TGSB_LOG_LEVEL", "TGSB_COMMAND", "TELEGRAM_BOT_TOKEN"):
        monkeypatch.delenv(name, raising=False)
    yield
    # The CLI installs a log handler on the (captured) stderr; remove it
    root = logging.getLogger()
    for handler in root.handlers[:]:
        if isinstance(handler, logs._BridgeHandler):
            root.removeHandler(handler)


def config_text(tmp_path: Path, port: int = 7583, pairs: bool = True) -> str:
    """Return a config file text using `tmp_path` for all data."""
    text = f"""\
# my config
[bridge]
database = "{tmp_path / "data" / "bridge.sqlite3"}"
media_dir = "{tmp_path / "data" / "media"}"

[signal]
account = "{ACCOUNT}"
rpc_host = "127.0.0.1"
rpc_port = {port}
"""
    if pairs:
        text += f"""
[[pairs]]
name = "family"
telegram_chat_id = {CHAT_ID}
signal_group_id = "{GROUP_ID}"
"""
    return text


@pytest.fixture
def config_path(tmp_path, signal_cli):
    """A config file pointing to the fake signal-cli daemon."""
    path = tmp_path / "bridge.toml"
    path.write_text(config_text(tmp_path, signal_cli.port))
    return path


@pytest.fixture
def offline_config(tmp_path):
    """A config file without a running signal-cli daemon."""
    path = tmp_path / "bridge.toml"
    path.write_text(config_text(tmp_path, port=1))
    return path


@pytest.fixture
def bot_api(monkeypatch):
    """Fake Telegram Bot API used by all Telegram sides the CLI creates."""
    api = FakeBotApi()
    api.handlers["getChat"] = lambda params: {
        "id": int(params["chat_id"]),
        "type": "supergroup",
        "title": "Family TG",
        "accent_color_id": 0,
        "max_reaction_count": 11,
    }
    api.handlers["getChatMember"] = lambda params: {
        "status": "administrator",
        "user": BOT_USER,
        "can_be_edited": False,
        "is_anonymous": False,
        "can_manage_chat": True,
        "can_delete_messages": True,
        "can_manage_video_chats": False,
        "can_restrict_members": False,
        "can_promote_members": False,
        "can_change_info": False,
        "can_invite_users": True,
        "can_post_stories": False,
        "can_edit_stories": False,
        "can_delete_stories": False,
    }
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", TOKEN)

    def make_side(config):
        """Create a Telegram side using the fake API."""
        return TelegramSide(
            "",
            config.telegram,
            config.bridge.media_dir,
            max_download_size=1000,
            bot=api.make_bot(),
        )

    monkeypatch.setattr(cli, "make_telegram_side", make_side)
    return api


def invoke(config: Path | None, *args: str, input: str | None = None):
    """Run the CLI with `--config config` and return the result."""
    runner = CliRunner()
    argv = ["--config", str(config), *args] if config is not None else list(args)
    return runner.invoke(
        cli.app, argv, input=input, env={"COLUMNS": "200"}, catch_exceptions=False
    )


DEGRADED = {
    "reason": "bot was removed from the chat",
    "since": "2026-11-15T11:00:00+00:00",
    "direction": "signal->telegram",
}


def write_fresh_status(
    config: Path,
    *,
    running: bool = True,
    age: float = 0,
    degraded: bool = False,
    sides: dict[str, bool | None] | None = None,
    started: datetime | None = None,
) -> Path:
    """Write a status file as the running bridge would.

    The bridge started a minute before `now` (or at `started`); sides
    with a result were checked at `now`.
    """
    path = load_config(config).bridge.database.parent / "status.json"
    now = datetime.now(UTC) - timedelta(seconds=age)
    if started is None:
        started = now - timedelta(minutes=1)
    if sides is None:
        sides = {"telegram": True, "signal": True}
    status = build_status(
        {
            "running": running,
            "sides": {
                name: {
                    "ok": ok,
                    "detail": f"{name} is {'up' if ok else 'down'}",
                    "checked_at": None if ok is None else now.isoformat(),
                }
                for name, ok in sides.items()
            },
            "queues": {"family:telegram->signal": 3},
            "pairs": {
                "family": {
                    "last_error": "boom happened",
                    "last_error_at": None,
                    "degraded": DEGRADED if degraded else None,
                }
            },
            "counters": {"forwarded": 12},
        },
        {"message_map": 4},
        started_at=started,
        now=now,
    )
    write_status(path, status)
    return path


### General


def test_version():
    """`version` prints the package version."""
    result = invoke(None, "version")
    assert result.exit_code == 0
    assert __version__ in result.output


def test_main_module():
    """`python -m tg_signal_bridge` uses the same app."""
    import tg_signal_bridge.__main__ as main

    assert main.app is cli.app


def test_help_lists_commands():
    """The help shows the command groups."""
    result = invoke(None, "--help")
    assert result.exit_code == 0
    for name in ("run", "health", "status", "config", "pairs", "telegram", "signal"):
        assert name in result.output


def test_config_from_env(tmp_path, monkeypatch):
    """The config path can come from TGSB_CONFIG."""
    path = tmp_path / "bridge.toml"
    path.write_text(config_text(tmp_path))
    monkeypatch.setenv("TGSB_CONFIG", str(path))
    result = CliRunner().invoke(cli.app, ["config", "validate"])
    assert result.exit_code == 0, result.output


def test_invalid_log_level(offline_config):
    """An unknown log level is a config error."""
    result = invoke(offline_config, "--log-level", "LOUD", "config", "validate")
    assert result.exit_code == cli.EXIT_CONFIG
    assert "invalid log level" in result.stderr


### config


def test_config_init(tmp_path):
    """`config init` writes the example config, only with --force twice."""
    path = tmp_path / "sub" / "bridge.toml"
    result = invoke(path, "config", "init")
    assert result.exit_code == 0, result.output
    assert path.exists()
    assert "example" in path.read_text()
    result = invoke(path, "config", "init")
    assert result.exit_code == cli.EXIT_CONFIG
    assert "already exists" in result.stderr
    assert "--force" in result.stderr
    result = invoke(path, "config", "init", "--force")
    assert result.exit_code == 0


def test_config_validate_ok(offline_config):
    """A valid config validates; a missing token is reported as warning."""
    result = invoke(offline_config, "config", "validate")
    assert result.exit_code == 0, result.output
    assert "1 pair" in result.output
    assert "TELEGRAM_BOT_TOKEN" in result.stderr


def test_config_validate_errors(tmp_path):
    """Validation problems give the config exit code and a readable message."""
    path = tmp_path / "bridge.toml"
    path.write_text('[signal]\naccount = "12"\n')
    result = invoke(path, "config", "validate")
    assert result.exit_code == cli.EXIT_CONFIG
    assert "signal.account" in result.stderr


def test_config_validate_missing_file(tmp_path):
    """A missing config file suggests `config init`."""
    result = invoke(tmp_path / "nope.toml", "config", "validate")
    assert result.exit_code == cli.EXIT_CONFIG
    assert "not found" in result.stderr
    assert "config init" in result.stderr


def test_config_show_hides_token(offline_config, monkeypatch):
    """`config show` prints the config but never the token."""
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", TOKEN)
    result = invoke(offline_config, "config", "show")
    assert result.exit_code == 0, result.output
    assert TOKEN not in result.output
    assert "TELEGRAM_BOT_TOKEN" in result.output
    data = tomllib.loads(result.output)
    assert data["signal"]["account"] == ACCOUNT
    assert data["bridge"]["retry_horizon_minutes"] == 60
    assert data["pairs"][0]["name"] == "family"


def test_config_show_json(offline_config, monkeypatch):
    """`config show --json` outputs JSON; the token is only flagged as set."""
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", TOKEN)
    result = invoke(offline_config, "config", "show", "--json")
    assert result.exit_code == 0
    assert TOKEN not in result.output
    data = json.loads(result.output)
    assert data["telegram_token_set"] is True
    assert data["config"]["pairs"][0]["telegram_chat_id"] == CHAT_ID


### pairs


def test_pairs_list(offline_config):
    """`pairs list` shows the configured pairs."""
    result = invoke(offline_config, "pairs", "list")
    assert result.exit_code == 0
    assert "family" in result.output
    assert str(CHAT_ID) in result.output
    assert GROUP_ID in result.output


def test_pairs_list_json(offline_config):
    """`pairs list --json` outputs the pairs as JSON."""
    result = invoke(offline_config, "pairs", "list", "--json")
    data = json.loads(result.output)
    assert data[0]["name"] == "family"
    assert data[0]["enabled"] is True
    assert data[0]["disabled_types"] == []


def test_pairs_add_remove(offline_config):
    """Pairs can be added (with disabled types) and removed."""
    result = invoke(
        offline_config,
        "pairs",
        "add",
        "work",
        "--telegram-chat-id",
        "-1009",
        "--signal-group-id",
        OTHER_GROUP,
        "--disable",
        "reactions",
        "--disable",
        "polls",
    )
    assert result.exit_code == 0, result.output
    config = load_config(offline_config)
    pair = config.pairs[1]
    assert pair.name == "work"
    assert pair.telegram_chat_id == -1009
    assert not pair.forward.reactions
    assert not pair.forward.polls
    assert pair.forward.text
    assert "# my config" in offline_config.read_text()
    result = invoke(offline_config, "pairs", "remove", "work")
    assert result.exit_code == 0
    assert [p.name for p in load_config(offline_config).pairs] == ["family"]


def test_pairs_add_invalid(offline_config):
    """Conflicting or invalid pairs are rejected without changing the file."""
    before = offline_config.read_text()
    result = invoke(
        offline_config,
        "pairs",
        "add",
        "family",
        "--telegram-chat-id",
        "-1009",
        "--signal-group-id",
        OTHER_GROUP,
    )
    assert result.exit_code == cli.EXIT_USAGE
    assert "invalid argument" in result.stderr
    assert "already used" in result.stderr
    result = invoke(
        offline_config,
        "pairs",
        "add",
        "x",
        "--telegram-chat-id",
        "-1009",
        "--signal-group-id",
        "not base64!",
    )
    assert result.exit_code == cli.EXIT_USAGE
    assert offline_config.read_text() == before


def test_pairs_add_unknown_type(offline_config):
    """Unknown content types are usage errors."""
    result = invoke(
        offline_config,
        "pairs",
        "add",
        "x",
        "--telegram-chat-id",
        "-1009",
        "--signal-group-id",
        OTHER_GROUP,
        "--disable",
        "gifs",
    )
    assert result.exit_code == 2


def test_pairs_remove_unknown(offline_config):
    """Removing an unknown pair fails."""
    result = invoke(offline_config, "pairs", "remove", "nope")
    assert result.exit_code == cli.EXIT_USAGE
    assert "unknown pair" in result.stderr
    assert "pairs list" in result.stderr


def test_pairs_enable_disable(offline_config):
    """Pairs can be disabled and enabled again."""
    result = invoke(offline_config, "pairs", "disable", "family")
    assert result.exit_code == 0
    assert load_config(offline_config).pairs[0].enabled is False
    result = invoke(offline_config, "pairs", "disable", "family")
    assert result.exit_code == 0
    assert "already" in result.output
    result = invoke(offline_config, "pairs", "enable", "family")
    assert load_config(offline_config).pairs[0].enabled is True


def test_pairs_add_check(config_path, bot_api):
    """With --check, the chat and group must be reachable."""
    args = ["pairs", "add", "work", "--telegram-chat-id", "-1009"]
    result = invoke(config_path, *args, "--signal-group-id", OTHER_GROUP, "--check")
    assert result.exit_code == 1
    assert "not a member" in result.stderr
    assert len(load_config(config_path).pairs) == 1
    # The group check passes once the account is a member of the group
    path = config_path
    path.write_text(path.read_text().replace(GROUP_ID, OTHER_GROUP))
    result = invoke(path, *args, "--signal-group-id", GROUP_ID, "--check")
    assert result.exit_code == 0, result.output
    assert len(load_config(config_path).pairs) == 2


def test_pairs_add_check_telegram_fails(config_path, bot_api):
    """With --check, an unknown Telegram chat is reported."""
    bot_api.fail("getChat", 400, "Bad Request: chat not found")
    path = config_path
    path.write_text(path.read_text().replace(GROUP_ID, OTHER_GROUP))
    result = invoke(
        path,
        "pairs",
        "add",
        "work",
        "--telegram-chat-id",
        "-1009",
        "--signal-group-id",
        GROUP_ID,
        "--check",
    )
    assert result.exit_code == 1
    assert "chat not found" in result.stderr.lower()
    assert len(load_config(config_path).pairs) == 1


### telegram


def test_telegram_check(config_path, bot_api):
    """`telegram check` reports bot info and chat rights."""
    result = invoke(config_path, "telegram", "check")
    assert result.exit_code == 0, result.output
    assert "@bridge_bot" in result.output
    assert "Family TG" in result.output
    assert TOKEN not in result.output


def test_telegram_check_json(config_path, bot_api):
    """`telegram check --json` outputs bot and chat details."""
    result = invoke(config_path, "telegram", "check", "--json")
    data = json.loads(result.output)
    assert data["bot"]["username"] == "bridge_bot"
    assert data["chats"]["family"]["is_admin"] is True
    assert data["problems"] == []


def test_telegram_check_problems(config_path, bot_api):
    """Missing admin rights and privacy mode are reported as problems."""
    bot_api.handlers["getMe"] = lambda params: dict(
        BOT_USER, can_read_all_group_messages=False
    )
    bot_api.handlers["getChatMember"] = lambda params: {
        "status": "member",
        "user": BOT_USER,
    }
    result = invoke(config_path, "telegram", "check")
    assert result.exit_code == 1
    assert "privacy mode" in result.output.lower()
    assert "admin" in result.output


def test_telegram_check_chat_error(config_path, bot_api):
    """A chat the bot cannot access is a problem."""
    bot_api.fail("getChat", 400, "Bad Request: chat not found")
    result = invoke(config_path, "telegram", "check")
    assert result.exit_code == 1
    assert "chat not found" in result.output.lower()


def test_telegram_check_bad_token(config_path, bot_api):
    """A rejected token gives a clear error, never the token itself."""
    bot_api.fail("getMe", 401, "Unauthorized")
    result = invoke(config_path, "telegram", "check")
    assert result.exit_code == cli.EXIT_REJECTED
    assert "rejected" in result.stderr
    assert TOKEN not in result.output


def test_telegram_check_no_token(config_path):
    """A missing token is a config error."""
    result = invoke(config_path, "telegram", "check")
    assert result.exit_code == cli.EXIT_CONFIG
    assert "TELEGRAM_BOT_TOKEN" in result.stderr


def update(update_id: int, chat: dict) -> dict:
    """Return a minimal message update in `chat`."""
    return {
        "update_id": update_id,
        "message": {
            "message_id": update_id,
            "date": 1_700_000_000,
            "chat": chat,
            "from": {"id": 42, "is_bot": False, "first_name": "Alice"},
            "text": "hi",
        },
    }


def test_telegram_chats(config_path, bot_api):
    """`telegram chats` lists the chats seen in pending updates."""
    bot_api.updates = [
        update(1, {"id": -100777, "type": "supergroup", "title": "Club"}),
        update(2, {"id": -100777, "type": "supergroup", "title": "Club"}),
        update(3, {"id": 42, "type": "private", "first_name": "Alice"}),
    ]
    result = invoke(config_path, "telegram", "chats")
    assert result.exit_code == 0, result.output
    assert "-100777" in result.output
    assert "Club" in result.output
    # no update gets confirmed
    assert all("offset" not in c.params for c in bot_api.calls_to("getUpdates"))
    result = invoke(config_path, "telegram", "chats", "--json")
    data = json.loads(result.output)
    assert [c["id"] for c in data] == [-100777, 42]


def test_telegram_chats_empty(config_path, bot_api):
    """Without updates, the user is told to send a message first."""
    result = invoke(config_path, "telegram", "chats")
    assert result.exit_code == 0
    assert "send a message" in result.output.lower()


def test_telegram_chats_bridge_running(config_path, bot_api):
    """While the bridge runs, listing chats needs --force."""
    write_fresh_status(config_path)
    result = invoke(config_path, "telegram", "chats")
    assert result.exit_code == 1
    assert "running" in result.stderr
    assert bot_api.calls_to("getUpdates") == []
    result = invoke(config_path, "telegram", "chats", "--force")
    assert result.exit_code == 0


### signal


def test_signal_groups(config_path, signal_cli):
    """`signal groups` lists groups with IDs and member counts."""
    result = invoke(config_path, "signal", "groups")
    assert result.exit_code == 0, result.output
    assert GROUP_ID in result.output
    assert "Family" in result.output
    result = invoke(config_path, "signal", "groups", "--json")
    data = json.loads(result.output)
    assert data == [{"id": GROUP_ID, "name": "Family", "members": 2}]


def test_signal_unavailable(offline_config):
    """An unreachable daemon gives the unavailable exit code and a hint."""
    result = invoke(offline_config, "signal", "groups")
    assert result.exit_code == cli.EXIT_UNAVAILABLE
    assert "signal-cli" in result.stderr


def test_signal_status(config_path, signal_cli):
    """`signal status` shows the daemon version and the account state."""
    result = invoke(config_path, "signal", "status")
    assert result.exit_code == 0, result.output
    assert "0.13.99" in result.output
    assert ACCOUNT in result.output
    result = invoke(config_path, "signal", "status", "--json")
    data = json.loads(result.output)
    assert data["registered"] is True
    assert data["version"] == "0.13.99"


def test_signal_status_unregistered(config_path, signal_cli):
    """An unregistered account fails the status command."""
    signal_cli.accounts = {}
    result = invoke(config_path, "signal", "status")
    assert result.exit_code == 1
    assert "not registered" in result.output
    assert "signal register" in result.output


def test_signal_register(config_path, signal_cli):
    """`signal register` starts the registration."""
    result = invoke(
        config_path, "signal", "register", "+4917000000", "--voice", "--captcha", "tok"
    )
    assert result.exit_code == 0, result.output
    assert signal_cli.calls("register")[-1] == {
        "account": "+4917000000",
        "captcha": "tok",
        "voice": True,
    }
    assert "signal verify" in result.output


def test_signal_register_needs_captcha(config_path, signal_cli):
    """If a captcha is required, the captcha URL and instructions are shown."""
    signal_cli.fail_next(
        "register", USER_ERROR, "Captcha required for verification, use --captcha"
    )
    result = invoke(config_path, "signal", "register", "+4917000000")
    assert result.exit_code == cli.EXIT_REJECTED
    assert "https://signalcaptchas.org/registration/generate.html" in result.output
    assert "--captcha" in result.output


def test_signal_register_invalid_number(config_path):
    """Numbers must be in international format."""
    result = invoke(config_path, "signal", "register", "0170000")
    assert result.exit_code == 2


def test_signal_verify(config_path, signal_cli):
    """`signal verify` finishes the registration."""
    result = invoke(
        config_path, "signal", "verify", "+4917000000", "123-456", "--pin", "1234"
    )
    assert result.exit_code == 0, result.output
    assert signal_cli.calls("verify")[-1] == {
        "account": "+4917000000",
        "verificationCode": "123456",
        "pin": "1234",
    }
    assert "signal-cli ignores the PIN otherwise" in result.stdout


def test_signal_verify_rejected(config_path, signal_cli):
    """A rejected code gives the rejected exit code."""
    signal_cli.fail_next("verify", USER_ERROR, "Verification failed")
    result = invoke(
        config_path, "signal", "verify", "+4917000000", "111111", input="\n"
    )
    assert result.exit_code == cli.EXIT_REJECTED
    assert "Verification failed" in result.stderr


def test_signal_set_pin(config_path, signal_cli):
    """`signal set-pin` sets the registration lock PIN (prompted)."""
    signal_cli.set_handler("setPin", lambda params: {})
    result = invoke(config_path, "signal", "set-pin", input="123456\n123456\n")
    assert result.exit_code == 0, result.output
    assert signal_cli.calls("setPin")[-1] == {"account": ACCOUNT, "pin": "123456"}
    assert "123456" not in result.stdout.replace("123456\n123456", "")


def test_signal_set_pin_unsupported(config_path, signal_cli):
    """A daemon without setPin support gives a clear message."""
    signal_cli.fail_next("setPin", METHOD_NOT_FOUND, "Method not implemented")
    signal_cli.set_handler("setPin", lambda params: {})
    result = invoke(config_path, "signal", "set-pin", "123456")
    assert result.exit_code == cli.EXIT_REJECTED
    assert "not supported" in result.stderr


def test_signal_set_profile(config_path, signal_cli):
    """`signal set-profile` sets the profile name."""
    signal_cli.set_handler("updateProfile", lambda params: {})
    result = invoke(config_path, "signal", "set-profile", "--name", "Bridge")
    assert result.exit_code == 0, result.output
    assert signal_cli.calls("updateProfile")[-1] == {
        "account": ACCOUNT,
        "givenName": "Bridge",
    }


### users and db


def store_call(config: Path, func):
    """Run `func(store)` on the configured store and return its result."""

    async def main():
        async with Store(load_config(config).bridge.database) as store:
            return await func(store)

    return asyncio.run(main())


def test_users_link_list_unlink(offline_config):
    """Users can be linked, listed and unlinked."""
    tg_user = Sender(Platform.TELEGRAM, "42", "Alice TG")
    store_call(offline_config, lambda store: store.upsert_user(tg_user))
    result = invoke(offline_config, "users", "link", "42", ALICE_UUID)
    assert result.exit_code == 0, result.output
    result = invoke(offline_config, "users", "list")
    assert result.exit_code == 0
    assert "Alice TG" in result.output
    assert ALICE_UUID in result.output
    result = invoke(offline_config, "users", "list", "--json")
    data = json.loads(result.output)
    assert data["links"] == [{"telegram_user_id": "42", "signal_user_id": ALICE_UUID}]
    assert {u["user_id"] for u in data["users"]} == {"42", ALICE_UUID}
    result = invoke(offline_config, "users", "unlink", "42")
    assert result.exit_code == 0
    assert store_call(offline_config, lambda store: store.list_links()) == []
    result = invoke(offline_config, "users", "unlink", "42")
    assert result.exit_code == 1


@pytest.mark.parametrize(
    ("tg_id", "signal_id"),
    [("abc", ALICE_UUID), ("42", "not-a-uuid"), ("-5", ALICE_UUID)],
)
def test_users_link_invalid(offline_config, tg_id, signal_id):
    """Invalid user IDs are usage errors."""
    result = invoke(offline_config, "users", "link", "--", tg_id, signal_id)
    assert result.exit_code == 2


def test_users_link_phone_number(config_path, signal_cli):
    """Phone numbers are resolved to the Signal UUID via signal-cli."""
    signal_cli.set_handler(
        "getUserStatus",
        lambda params: [
            {
                "recipient": params["recipient"][0],
                "number": ALICE_NUMBER,
                "uuid": ALICE_UUID,
                "isRegistered": True,
            }
        ],
    )
    result = invoke(config_path, "users", "link", "42", ALICE_NUMBER)
    assert result.exit_code == 0, result.output
    assert signal_cli.calls("getUserStatus")[-1] == {
        "account": ACCOUNT,
        "recipient": [ALICE_NUMBER],
    }
    links = store_call(config_path, lambda store: store.list_links())
    assert [(t.user_id, s.user_id) for t, s in links] == [("42", ALICE_UUID)]
    result = invoke(config_path, "users", "unlink", ALICE_NUMBER)
    assert result.exit_code == 0, result.output
    assert store_call(config_path, lambda store: store.list_links()) == []


def test_users_link_phone_number_unknown(config_path, signal_cli):
    """A number without Signal account fails clearly."""
    signal_cli.set_handler(
        "getUserStatus",
        lambda params: [
            {
                "recipient": ALICE_NUMBER,
                "number": ALICE_NUMBER,
                "uuid": None,
                "isRegistered": False,
            }
        ],
    )
    result = invoke(config_path, "users", "link", "42", ALICE_NUMBER)
    assert result.exit_code == cli.EXIT_FAILURE
    assert "no Signal account" in result.stderr


def test_users_link_phone_number_offline(offline_config):
    """Resolving a number needs the signal-cli daemon."""
    result = invoke(offline_config, "users", "link", "42", ALICE_NUMBER)
    assert result.exit_code == cli.EXIT_UNAVAILABLE


def test_db_stats_and_cleanup(offline_config):
    """`db stats` shows table sizes; `db cleanup` purges expired rows."""
    store_call(offline_config, lambda store: store.stats())
    result = invoke(offline_config, "db", "stats", "--json")
    assert result.exit_code == 0, result.output
    data = json.loads(result.output)
    assert data["message_map"] == 0
    result = invoke(offline_config, "db", "stats")
    assert "message_map" in result.output
    result = invoke(offline_config, "db", "cleanup", "--retention-days", "7")
    assert result.exit_code == 0, result.output
    assert "0" in result.output
    for days in ("1", "3651"):
        result = invoke(offline_config, "db", "cleanup", "--retention-days", days)
        assert result.exit_code == 2
    result = invoke(offline_config, "db", "cleanup", "--retention-days", "2")
    assert result.exit_code == 0


def test_read_only_commands_do_not_create_db(offline_config):
    """`db stats` and `users list` never create (or migrate) the database."""
    database = load_config(offline_config).bridge.database
    for args in (("db", "stats"), ("users", "list")):
        result = invoke(offline_config, *args)
        assert result.exit_code == cli.EXIT_FAILURE
        assert "database not found" in result.stderr
    assert not database.exists()
    result = invoke(offline_config, "status")
    assert not database.exists()


### status and health


def test_status(offline_config):
    """`status` shows the status file content and store stats."""
    write_fresh_status(offline_config, age=5)
    store_call(offline_config, lambda store: store.stats())
    result = invoke(offline_config, "status")
    assert result.exit_code == 0, result.output
    assert "family" in result.output
    assert "boom happened" in result.output
    assert "forwarded" in result.output
    result = invoke(offline_config, "status", "--json")
    data = json.loads(result.output)
    assert data["status"]["bridge"]["counters"] == {"forwarded": 12}
    assert data["healthy"] is True
    assert "message_map" in data["store"]


def test_status_degraded(offline_config):
    """Degraded pairs are shown with their reason."""
    write_fresh_status(offline_config, degraded=True)
    result = invoke(offline_config, "status")
    assert result.exit_code == 0, result.output
    assert "degraded" in result.output.lower()
    assert "bot was removed from the chat" in result.output


def test_status_not_running(offline_config):
    """Without a status file, `status` reports that the bridge is not running."""
    result = invoke(offline_config, "status")
    assert result.exit_code == 1
    assert "not running" in result.output.lower()


def test_health_quick(offline_config):
    """`health --quick` checks the status file freshness only."""
    result = invoke(offline_config, "health", "--quick")
    assert result.exit_code == 1
    write_fresh_status(offline_config)
    result = invoke(offline_config, "health", "--quick")
    assert result.exit_code == 0, result.output
    write_fresh_status(offline_config, age=300)
    result = invoke(offline_config, "health", "--quick")
    assert result.exit_code == 1
    assert "stale" in result.output


def test_health_quick_degraded(offline_config):
    """Degraded pairs never make the quick health check fail, but warn."""
    write_fresh_status(offline_config, degraded=True)
    result = invoke(offline_config, "health", "--quick")
    assert result.exit_code == 0, result.output
    assert "degraded" in result.output
    assert "bot was removed" in result.output


def test_health_quick_side_down(offline_config):
    """A side recorded as down fails the quick health check."""
    write_fresh_status(offline_config, sides={"telegram": True, "signal": False})
    result = invoke(offline_config, "health", "--quick")
    assert result.exit_code == 1
    assert "signal is down" in result.output


def test_health_full_degraded(config_path, bot_api, signal_cli):
    """The full health check exits with EXIT_DEGRADED for degraded pairs."""
    write_fresh_status(config_path, degraded=True)
    result = invoke(config_path, "health")
    assert result.exit_code == cli.EXIT_DEGRADED == 6
    assert "bot was removed" in result.output


def test_health_help_documents_exit_codes():
    """The health help lists the exit codes."""
    result = invoke(None, "health", "--help")
    assert "exit code" in result.output.lower()
    assert "degraded" in result.output.lower()


def test_health_quick_bad_config(tmp_path):
    """`health --quick` fails (exit 1) if the config cannot be loaded."""
    result = invoke(tmp_path / "missing.toml", "health", "--quick")
    assert result.exit_code == 1


def test_health_full(config_path, bot_api, signal_cli):
    """The full health check also checks both sides."""
    write_fresh_status(config_path)
    result = invoke(config_path, "health")
    assert result.exit_code == 0, result.output
    assert "telegram" in result.output
    assert "@bridge_bot" in result.output
    assert "0.13.99" in result.output
    result = invoke(config_path, "health", "--json")
    data = json.loads(result.output)
    assert data["ok"] is True
    assert {c["name"] for c in data["checks"]} == {"status", "telegram", "signal"}


def test_health_full_failures(config_path, bot_api, signal_cli):
    """Failing sides make the full health check fail."""
    write_fresh_status(config_path)
    bot_api.fail("getMe", 401, "Unauthorized")
    signal_cli.accounts = {}
    result = invoke(config_path, "health", "--json")
    assert result.exit_code == 1
    assert TOKEN not in result.output
    data = json.loads(result.output)
    checks = {c["name"]: c for c in data["checks"]}
    assert checks["status"]["ok"] is True
    bot_api.fail("getMe", 401, "Unauthorized")
    result = invoke(config_path, "health")
    assert result.exit_code == 1
    assert TOKEN not in result.output
    assert checks["telegram"]["ok"] is False
    assert checks["signal"]["ok"] is False


### run


class SelfStoppingSide(FakeSide):
    """Fake side which sends SIGTERM to the process once the bridge runs."""

    status_file: Path | None = None
    seen_status: dict | None = None

    async def start(self, sink) -> None:
        """Start and schedule the termination signal."""
        await super().start(sink)
        if self.status_file is not None:
            asyncio.get_running_loop().create_task(self._stop_later())

    async def _stop_later(self) -> None:
        """Wait for the first status file, then send SIGTERM."""
        for _ in range(200):
            if self.status_file.exists():
                break
            await asyncio.sleep(0.01)
        self.seen_status = read_status(self.status_file)
        os.kill(os.getpid(), signal.SIGTERM)


@pytest.fixture
def fake_sides(monkeypatch, offline_config):
    """Make `run` use fake sides; the Signal side stops the bridge."""
    telegram = FakeSide(Platform.TELEGRAM)
    signal_side = SelfStoppingSide(Platform.SIGNAL)
    signal_side.status_file = load_config(offline_config).bridge.database.parent / (
        "status.json"
    )
    monkeypatch.setattr(cli, "make_telegram_side", lambda config: telegram)
    monkeypatch.setattr(cli, "make_signal_side", lambda config: signal_side)
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", TOKEN)
    return telegram, signal_side


def test_run_until_sigterm(offline_config, fake_sides):
    """`run` runs the bridge until SIGTERM and shuts down gracefully."""
    telegram, signal_side = fake_sides
    result = invoke(offline_config, "run")
    assert result.exit_code == 0, result.output
    assert signal_side.seen_status["bridge"]["running"] is True
    assert telegram.stop_calls == 1
    assert signal_side.stop_calls == 1
    final = read_status(signal_side.status_file)
    assert final["bridge"]["running"] is False
    # the default handler is restored afterwards
    assert signal.getsignal(signal.SIGTERM) == signal.SIG_DFL


def test_run_without_token(offline_config, fake_sides, monkeypatch):
    """`run` needs the bot token."""
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN")
    result = invoke(offline_config, "run")
    assert result.exit_code == cli.EXIT_CONFIG
    assert "TELEGRAM_BOT_TOKEN" in result.stderr


def test_run_side_start_fails(offline_config, fake_sides, monkeypatch):
    """A side failing to start ends `run` with an error exit code."""
    from tg_signal_bridge.model import TransientError

    telegram, _ = fake_sides

    async def broken_start(sink):
        raise TransientError("network down")

    monkeypatch.setattr(telegram, "start", broken_start)
    result = invoke(offline_config, "run")
    assert result.exit_code == cli.EXIT_UNAVAILABLE
    assert "network down" in result.stderr


def test_bot_api_failure_class_available():
    """Sanity check for the fake API helpers used above."""
    assert issubclass(ApiFailure, Exception)


def test_run_unexpected_error(offline_config, fake_sides, monkeypatch):
    """Unexpected errors are logged (redacted) and end `run` with exit 1."""
    telegram, _ = fake_sides

    async def broken_start(sink):
        raise RuntimeError(f"bug with token {TOKEN}")

    monkeypatch.setattr(telegram, "start", broken_start)
    result = invoke(offline_config, "run")
    assert result.exit_code == cli.EXIT_FAILURE
    assert "unexpected error" in result.stderr


### Follow-ups: config edits


def test_pairs_remove_last_then_add(offline_config):
    """Removing the last pair and adding a new one works."""
    assert invoke(offline_config, "pairs", "remove", "family").exit_code == 0
    result = invoke(
        offline_config,
        "pairs",
        "add",
        "work",
        "--telegram-chat-id",
        "-1009",
        "--signal-group-id",
        OTHER_GROUP,
    )
    assert result.exit_code == 0, result.output
    assert [p.name for p in load_config(offline_config).pairs] == ["work"]


def test_pairs_set(offline_config):
    """`pairs set` changes content switches of a pair."""
    result = invoke(
        offline_config,
        "pairs",
        "set",
        "family",
        "--disable",
        "media",
        "--disable",
        "polls",
    )
    assert result.exit_code == 0, result.output
    assert "Restart the bridge to apply the change (just restart)" in result.output
    forward = load_config(offline_config).pairs[0].forward
    assert not forward.media and not forward.polls
    result = invoke(offline_config, "pairs", "set", "family", "--enable", "media")
    assert result.exit_code == 0
    forward = load_config(offline_config).pairs[0].forward
    assert forward.media and not forward.polls
    data = tomllib.loads(offline_config.read_text())
    assert data["pairs"][0]["forward"] == {"polls": False}
    # no change
    result = invoke(offline_config, "pairs", "set", "family", "--enable", "media")
    assert "unchanged" in result.output


def test_pairs_set_errors(offline_config):
    """`pairs set` needs a change, a known pair and no conflicting flags."""
    assert invoke(offline_config, "pairs", "set", "family").exit_code == 2
    result = invoke(offline_config, "pairs", "set", "nope", "--disable", "media")
    assert result.exit_code == cli.EXIT_USAGE
    result = invoke(
        offline_config,
        "pairs",
        "set",
        "family",
        "--disable",
        "media",
        "--enable",
        "media",
    )
    assert result.exit_code == cli.EXIT_USAGE


def test_restart_notes(offline_config):
    """Removals and disables take effect live; other edits need a restart."""
    result = invoke(offline_config, "pairs", "disable", "family")
    assert "stops forwarding this pair within about 30 seconds" in result.output
    result = invoke(offline_config, "pairs", "enable", "family")
    assert "Restart the bridge to apply the change (just restart)" in result.output
    result = invoke(offline_config, "pairs", "remove", "family")
    assert "stops forwarding this pair within about 30 seconds" in result.output


def test_config_set_account(offline_config):
    """`config set-account` changes the Signal account."""
    result = invoke(offline_config, "config", "set-account", "+4915100000077")
    assert result.exit_code == 0, result.output
    assert load_config(offline_config).signal.account == "+4915100000077"
    assert "# my config" in offline_config.read_text()
    assert "Restart the bridge" in result.output
    result = invoke(offline_config, "config", "set-account", "0151")
    assert result.exit_code == 2


def test_cli_remove_survives_stale_migration(offline_config):
    """A stale config instance (bridge) cannot resurrect a removed pair."""
    from tg_signal_bridge.config import ConfigFile

    stale = ConfigFile(offline_config)
    stale.load()
    assert invoke(offline_config, "pairs", "remove", "family").exit_code == 0
    with stale.locked():
        stale.replace_telegram_chat_id(CHAT_ID, -1009)
    assert load_config(offline_config).pairs == []


def test_make_signal_side_download_limit(offline_config):
    """The Signal download limit comes from [signal] max_attachment_size_mb."""
    text = offline_config.read_text().replace(
        "rpc_port = 1\n", "rpc_port = 1\nmax_attachment_size_mb = 7\n"
    )
    offline_config.write_text(text)
    side = cli.make_signal_side(load_config(offline_config))
    assert side.max_download_size == 7 * 1024 * 1024


### Follow-ups: signal


def test_signal_challenge(config_path, signal_cli):
    """`signal challenge` submits the rate limit challenge."""
    signal_cli.set_handler("submitRateLimitChallenge", lambda params: {})
    result = invoke(
        config_path, "signal", "challenge", "tok-123", "signalcaptcha://abc"
    )
    assert result.exit_code == 0, result.output
    assert signal_cli.calls("submitRateLimitChallenge")[-1] == {
        "account": ACCOUNT,
        "challenge": "tok-123",
        "captcha": "signalcaptcha://abc",
    }


def test_signal_challenge_captcha_from_stdin(config_path, signal_cli):
    """The captcha can be read from stdin."""
    signal_cli.set_handler("submitRateLimitChallenge", lambda params: {})
    result = invoke(
        config_path, "signal", "challenge", "tok", "-", input="signalcaptcha://x\n"
    )
    assert result.exit_code == 0, result.output
    assert signal_cli.calls("submitRateLimitChallenge")[-1]["captcha"] == (
        "signalcaptcha://x"
    )


def test_signal_challenge_prompts(config_path, signal_cli):
    """Without arguments, instructions are printed and both are prompted."""
    signal_cli.set_handler("submitRateLimitChallenge", lambda params: {})
    result = invoke(
        config_path, "signal", "challenge", input="tok-9\nsignalcaptcha://y\n"
    )
    assert result.exit_code == 0, result.output
    assert "https://signalcaptchas.org/challenge/generate.html" in result.output
    assert signal_cli.calls("submitRateLimitChallenge")[-1] == {
        "account": ACCOUNT,
        "challenge": "tok-9",
        "captcha": "signalcaptcha://y",
    }


def test_signal_challenge_token_from_stdin(config_path, signal_cli):
    """`-` reads the token from stdin, too."""
    signal_cli.set_handler("submitRateLimitChallenge", lambda params: {})
    result = invoke(
        config_path, "signal", "challenge", "-", "signalcaptcha://z", input="tok-7\n"
    )
    assert result.exit_code == 0, result.output
    assert signal_cli.calls("submitRateLimitChallenge")[-1]["challenge"] == "tok-7"


def test_signal_challenge_no_input(config_path):
    """Without arguments and without input, the command aborts."""
    result = invoke(config_path, "signal", "challenge", input="")
    assert result.exit_code != 0
    assert "https://signalcaptchas.org/challenge/generate.html" in result.output


def test_signal_challenge_fails(config_path, signal_cli):
    """A failed submission prints the instructions and exits 5."""
    signal_cli.set_handler("submitRateLimitChallenge", lambda params: {})
    signal_cli.fail_next("submitRateLimitChallenge", USER_ERROR, "Invalid captcha")
    result = invoke(config_path, "signal", "challenge", "tok", "signalcaptcha://x")
    assert result.exit_code == cli.EXIT_REJECTED
    assert "Invalid captcha" in result.stderr
    assert "https://signalcaptchas.org/challenge/generate.html" in result.output


def test_signal_join(config_path, signal_cli):
    """`signal join` joins a group via invite link."""
    signal_cli.set_handler("joinGroup", lambda params: {"groupId": GROUP_ID})
    link = "https://signal.group/#CjQKIAbc"
    result = invoke(config_path, "signal", "join", link)
    assert result.exit_code == 0, result.output
    assert signal_cli.calls("joinGroup")[-1] == {"account": ACCOUNT, "uri": link}
    assert GROUP_ID in result.output


def test_signal_join_invalid_link(config_path):
    """Only signal.group links are accepted."""
    result = invoke(config_path, "signal", "join", "https://example.com/x")
    assert result.exit_code == 2


PIN_LOCKED = (
    "Verification failed! This number is locked with a pin. Hours remaining"
    " until reset: 0\nUse '--pin PIN_CODE' to specify the registration lock PIN"
)


def test_signal_verify_new_number(config_path, signal_cli, tty):
    """A new number is verified without a PIN and without a prompt."""
    result = invoke(config_path, "signal", "verify", "+4917000000", "123-456")
    assert result.exit_code == 0, result.output
    assert signal_cli.calls("verify") == [
        {"account": "+4917000000", "verificationCode": "123456"}
    ]
    assert "Next: set a PIN (`tgsb signal set-pin`)" in result.stdout


def test_signal_verify_locked_prompts_for_pin(config_path, signal_cli, tty):
    """A registration lock makes the CLI prompt for the PIN and retry."""
    signal_cli.fail_next("verify", USER_ERROR, PIN_LOCKED)
    result = invoke(
        config_path, "signal", "verify", "+4917000000", "123-456", input="9876\n"
    )
    assert result.exit_code == 0, result.output
    assert signal_cli.calls("verify") == [
        {"account": "+4917000000", "verificationCode": "123456"},
        {"account": "+4917000000", "verificationCode": "123456", "pin": "9876"},
    ]
    assert "9876" not in result.stdout
    assert "stays in place" in result.stdout
    assert "set-pin" not in result.stdout


def test_signal_verify_locked_without_tty(config_path, signal_cli):
    """Without a terminal, a registration lock is reported with a hint."""
    signal_cli.fail_next("verify", USER_ERROR, PIN_LOCKED)
    result = invoke(config_path, "signal", "verify", "+4917000000", "-", input="1\n")
    assert result.exit_code == cli.EXIT_REJECTED
    assert "registration lock" in result.stderr
    assert "--pin" in result.stderr
    assert len(signal_cli.calls("verify")) == 1


def test_signal_verify_locked_with_pin_option(config_path, signal_cli, tty):
    """With --pin, a rejected PIN is reported without a prompt."""
    signal_cli.fail_next("verify", USER_ERROR, PIN_LOCKED)
    result = invoke(
        config_path, "signal", "verify", "+4917000000", "1", "--pin", "1234"
    )
    assert result.exit_code == cli.EXIT_REJECTED
    assert len(signal_cli.calls("verify")) == 1


def test_signal_verify_code_from_stdin_then_pin_prompt(config_path, signal_cli, tty):
    """The code can come from stdin and the PIN from the prompt."""
    signal_cli.fail_next("verify", USER_ERROR, PIN_LOCKED)
    result = invoke(
        config_path, "signal", "verify", "+4917000000", "-", input="123-456\n9876\n"
    )
    assert result.exit_code == 0, result.output
    assert signal_cli.calls("verify")[-1] == {
        "account": "+4917000000",
        "verificationCode": "123456",
        "pin": "9876",
    }


def test_pin_lock_detected_in_long_messages(config_path, signal_cli, tty):
    """The PIN lock is detected beyond the truncated error text."""
    signal_cli.fail_next("verify", USER_ERROR, "x" * 200 + " " + PIN_LOCKED)
    result = invoke(config_path, "signal", "verify", "+4917000000", "1", input="9\n")
    assert result.exit_code == 0, result.output
    assert signal_cli.calls("verify")[-1]["pin"] == "9"


def test_signal_verify_wrong_pin(config_path, signal_cli, tty):
    """A wrong PIN at the prompt is reported, without another prompt."""
    signal_cli.fail_next("verify", USER_ERROR, PIN_LOCKED)
    signal_cli.fail_next("verify", USER_ERROR, "Verification failed! Invalid pin")
    result = invoke(config_path, "signal", "verify", "+4917000000", "1", input="0000\n")
    assert result.exit_code == cli.EXIT_REJECTED
    assert "Invalid pin" in result.stderr
    assert len(signal_cli.calls("verify")) == 2


def test_signal_verify_without_register(config_path, signal_cli):
    """Verifying without a pending registration hints at `register`."""
    signal_cli.fail_next(
        "verify", -3, "Verify error: No registration verification session active"
    )
    result = invoke(config_path, "signal", "verify", "+4917000000", "1")
    assert result.exit_code != 0
    assert "request a code first with `tgsb signal register NUMBER`" in result.stderr


def test_command_hints_use_tgsb_command(config_path, signal_cli, monkeypatch):
    """`TGSB_COMMAND` sets the command shown in hints, e.g. `just tgsb`."""
    monkeypatch.setenv("TGSB_COMMAND", "just tgsb")
    result = invoke(config_path, "signal", "verify", "+4917000000", "1")
    assert result.exit_code == 0, result.output
    assert "`just tgsb signal set-pin`" in result.stdout
    assert "`just tgsb signal set-profile --name NAME`" in result.stdout


def test_signal_register_captcha_from_stdin(config_path, signal_cli):
    """`--captcha -` reads the captcha token from stdin."""
    result = invoke(
        config_path,
        "signal",
        "register",
        "+4917000000",
        "--captcha",
        "-",
        input="signalcaptcha://tok\n",
    )
    assert result.exit_code == 0, result.output
    assert signal_cli.calls("register")[-1]["captcha"] == "signalcaptcha://tok"


### Follow-ups: status, health and errors


def test_status_stale_shows_degraded(offline_config):
    """Degraded reasons are shown for stale status files, marked stale."""
    write_fresh_status(offline_config, degraded=True, age=600)
    result = invoke(offline_config, "status")
    assert result.exit_code == 1
    assert "bot was removed from the chat (stale)" in result.output


def test_health_malformed_status(offline_config):
    """A status file with wrong types is invalid: exit 1, no traceback."""
    path = write_fresh_status(offline_config)
    data = json.loads(path.read_text())
    data["bridge"]["pairs"] = ["broken"]
    path.write_text(json.dumps(data))
    for args in (("health", "--quick"), ("status",)):
        result = invoke(offline_config, *args)
        assert result.exit_code == 1
        assert "invalid status file" in result.output
        assert "Traceback" not in result.output


def test_health_quick_only(offline_config):
    """`--only SIDE` ignores the other side and degraded pairs."""
    write_fresh_status(
        offline_config, degraded=True, sides={"telegram": False, "signal": True}
    )
    result = invoke(offline_config, "health", "--quick", "--only", "signal")
    assert result.exit_code == 0, result.output
    assert "degraded" not in result.output
    result = invoke(offline_config, "health", "--quick", "--only", "telegram")
    assert result.exit_code == 1
    # plain --quick with degraded pairs and a side down: side down -> 1
    write_fresh_status(offline_config, degraded=True)
    assert invoke(offline_config, "health", "--quick").exit_code == 0
    assert (
        invoke(offline_config, "health", "--quick", "--only", "signal").exit_code == 0
    )
    result = invoke(offline_config, "health", "--quick", "--only", "matrix")
    assert result.exit_code == 2
    result = invoke(offline_config, "health", "--only", "signal")
    assert result.exit_code == 2


def test_help_texts():
    """Help texts explain exit codes and the chats caveats."""
    result = invoke(None, "health", "--help")
    assert "Nagios" in result.output
    result = invoke(None, "telegram", "chats", "--help")
    assert "60" in result.output
    assert "100" in result.output
    assert "120" in result.output


def test_unexpected_error_in_helper(offline_config, monkeypatch):
    """Unexpected errors are logged (redacted), exit 1, no locals shown."""

    def broken(config):
        secret = TOKEN  # noqa: F841 - must not be shown as local variable
        raise RuntimeError("helper bug")

    monkeypatch.setattr(cli, "make_signal_side", broken)
    runner = CliRunner()
    result = runner.invoke(
        cli.app, ["--config", str(offline_config), "signal", "groups"]
    )
    assert result.exit_code == cli.EXIT_FAILURE
    assert "unexpected error" in result.stderr
    assert "helper bug" in result.stderr
    assert "secret" not in result.output


def test_debug_shows_tracebacks(offline_config):
    """`--debug` shows tracebacks of bridge errors."""
    result = invoke(offline_config, "--debug", "signal", "groups")
    assert result.exit_code == cli.EXIT_UNAVAILABLE
    assert "Traceback" in result.stderr
    result = invoke(offline_config, "signal", "groups")
    assert "Traceback" not in result.stderr


def test_no_input_or_network_under_lock(config_path, signal_cli, monkeypatch):
    """Prompts and checks happen before the config lock is taken."""
    from contextlib import contextmanager

    from tg_signal_bridge.config import ConfigFile

    events = []
    original = ConfigFile.locked

    @contextmanager
    def recording_locked(self, **kwargs):
        events.append("lock")
        with original(self, **kwargs) as config:
            yield config
        events.append("unlock")

    async def fake_check(config, pair):
        events.append("check")
        return []

    monkeypatch.setattr(ConfigFile, "locked", recording_locked)
    monkeypatch.setattr(cli, "_check_pair", fake_check)
    result = invoke(
        config_path,
        "pairs",
        "add",
        "work",
        "--telegram-chat-id",
        "-1009",
        "--signal-group-id",
        OTHER_GROUP,
        "--check",
    )
    assert result.exit_code == 0, result.output
    assert events == ["check", "lock", "unlock"]
    # prompting commands never take the lock
    events.clear()
    signal_cli.set_handler("setPin", lambda params: {})
    result = invoke(config_path, "signal", "set-pin", input="123456\n123456\n")
    assert result.exit_code == 0
    result = invoke(config_path, "signal", "verify", "+4917000000", "1", input="\n")
    assert result.exit_code == 0
    assert events == []


### Re-check fixes (N1-N9)


@pytest.fixture
def tty(monkeypatch):
    """Pretend stdin is a terminal, so that the CLI prompts."""
    monkeypatch.setattr(cli, "_stdin_is_tty", lambda: True)


def test_own_account_not_masked(config_path, signal_cli):
    """The operator's own account is shown in full (also in JSON)."""
    result = invoke(config_path, "signal", "status", "--json")
    assert json.loads(result.output)["account"] == ACCOUNT
    result = invoke(config_path, "config", "show")
    assert ACCOUNT in result.output
    result = invoke(config_path, "signal", "register", "+4917000000123")
    assert "tgsb signal verify +4917000000123 CODE" in result.output


def test_other_users_numbers_masked(config_path):
    """Numbers of other users are masked in `users list`."""
    other = Sender(Platform.SIGNAL, ALICE_UUID, "Alice", ALICE_NUMBER)
    store_call(config_path, lambda store: store.upsert_user(other))
    result = invoke(config_path, "users", "list")
    assert result.exit_code == 0, result.output
    assert ALICE_NUMBER not in result.output
    assert ALICE_NUMBER[-2:] in result.output
    result = invoke(config_path, "users", "list", "--json")
    assert ALICE_NUMBER not in result.output


def test_health_exit_codes_documented():
    """EXIT_DEGRADED has its own code and is documented."""
    assert cli.EXIT_DEGRADED == 6
    assert cli.EXIT_USAGE == 2
    result = invoke(None, "health", "--help")
    assert "6 degraded" in result.output


def test_health_quick_only_not_yet_checked(offline_config):
    """`--only` needs a real side check since the bridge start: exit 4."""
    write_fresh_status(offline_config, sides={"telegram": True, "signal": None})
    result = invoke(offline_config, "health", "--quick", "--only", "signal")
    assert result.exit_code == cli.EXIT_UNAVAILABLE
    assert "not yet checked" in result.output
    # plain --quick stays lenient (container start period)
    assert invoke(offline_config, "health", "--quick").exit_code == 0
    write_fresh_status(offline_config, sides={"telegram": True})
    result = invoke(offline_config, "health", "--quick", "--only", "signal")
    assert result.exit_code == cli.EXIT_UNAVAILABLE


def test_health_quick_started_after(offline_config):
    """`--started-after` rejects status files of an older bridge process."""
    started = datetime.now(UTC) - timedelta(minutes=1)
    write_fresh_status(offline_config, started=started)
    before = str(started.timestamp() - 5)
    after = str(started.timestamp() + 5)
    result = invoke(offline_config, "health", "--quick", "--started-after", before)
    assert result.exit_code == 0, result.output
    result = invoke(offline_config, "health", "--quick", "--started-after", after)
    assert result.exit_code == cli.EXIT_UNAVAILABLE
    result = invoke(
        offline_config,
        "health",
        "--quick",
        "--only",
        "signal",
        "--started-after",
        before,
    )
    assert result.exit_code == 0, result.output


def test_run_writes_started_at(offline_config, fake_sides):
    """The run loop writes started_at in its first status write."""
    _, signal_side = fake_sides
    before = datetime.now(UTC)
    result = invoke(offline_config, "run")
    assert result.exit_code == 0, result.output
    started = datetime.fromisoformat(signal_side.seen_status["started_at"])
    assert before - timedelta(seconds=1) <= started <= datetime.now(UTC)
    final = read_status(signal_side.status_file)
    assert final["started_at"] == signal_side.seen_status["started_at"]


@pytest.mark.parametrize("number", [" +4917000000 ", "+4917000000\n"])
def test_phone_number_stripped(config_path, signal_cli, number):
    """Phone numbers are stripped."""
    result = invoke(config_path, "signal", "register", number)
    assert result.exit_code == 0, result.output
    assert signal_cli.calls("register")[-1]["account"] == "+4917000000"


@pytest.mark.parametrize("number", ["+4917000000x", "+49170\n00000"])
def test_phone_number_full_match(config_path, number):
    """Only complete phone numbers are accepted."""
    assert invoke(config_path, "signal", "register", number).exit_code == 2


def test_config_lock_notice(offline_config, monkeypatch):
    """CLI edits wait for the lock (timeout 30) and tell the user."""
    import fcntl

    from tg_signal_bridge.config import ConfigFile

    seen = {}
    original = ConfigFile.locked

    def spy(self, **kwargs):
        seen.update(kwargs)
        kwargs["on_wait"]()
        return original(self, **kwargs)

    monkeypatch.setattr(ConfigFile, "locked", spy)
    result = invoke(offline_config, "pairs", "disable", "family")
    assert result.exit_code == 0, result.output
    assert seen["timeout"] == 30
    assert "waiting for config lock" in result.stderr
    del fcntl


@pytest.mark.parametrize(
    "link", ["https://signal.group/#abc def", "https://signal.group/#abc\nx"]
)
def test_signal_join_rejects_whitespace(config_path, link):
    """Group links with whitespace inside are rejected."""
    assert invoke(config_path, "signal", "join", link).exit_code == 2


def test_signal_join_strips_link(config_path, signal_cli):
    """Surrounding whitespace is stripped from group links."""
    signal_cli.set_handler("joinGroup", lambda params: {"groupId": GROUP_ID})
    result = invoke(config_path, "signal", "join", "  https://signal.group/#abc\n")
    assert result.exit_code == 0, result.output
    assert signal_cli.calls("joinGroup")[-1]["uri"] == "https://signal.group/#abc"


def test_users_unlink_normalizes_uuid(offline_config):
    """`users unlink` accepts UUIDs in any case."""
    assert invoke(offline_config, "users", "link", "42", ALICE_UUID).exit_code == 0
    result = invoke(offline_config, "users", "unlink", ALICE_UUID.upper())
    assert result.exit_code == 0, result.output
    assert store_call(offline_config, lambda store: store.list_links()) == []


def test_status_outdated_schema(offline_config):
    """An outdated database schema is shown as such."""
    import sqlite3

    database = load_config(offline_config).bridge.database
    database.parent.mkdir(parents=True)
    sqlite3.connect(database).close()
    write_fresh_status(offline_config)
    result = invoke(offline_config, "status")
    assert "Database: outdated schema" in result.output


def _started_after(offline_config, epoch: float, *only: str):
    """Run `health --quick [--only ...] --started-after EPOCH`."""
    extra = ["--only", only[0]] if only else []
    return invoke(
        offline_config, "health", "--quick", *extra, "--started-after", str(epoch)
    )


def test_started_after_upgrade_cases(offline_config):
    """Upgrade check: everything before a fresh new start is pending (4)."""
    restart = datetime.now(UTC) - timedelta(seconds=30)
    epoch = restart.timestamp()
    status_file = load_config(offline_config).bridge.database.parent / "status.json"
    # missing file
    assert _started_after(offline_config, epoch, "signal").exit_code == 4
    # previous container's final status: running=false, old started_at
    write_fresh_status(
        offline_config, running=False, started=restart - timedelta(hours=1)
    )
    assert _started_after(offline_config, epoch, "signal").exit_code == 4
    # stale file (even with a new start time)
    write_fresh_status(offline_config, age=600, started=restart + timedelta(seconds=1))
    assert _started_after(offline_config, epoch, "signal").exit_code == 4
    # unreadable file
    status_file.write_text("{broken")
    assert _started_after(offline_config, epoch, "signal").exit_code == 4
    # new start, side not checked yet
    new = restart + timedelta(seconds=5)
    write_fresh_status(
        offline_config, started=new, sides={"telegram": True, "signal": None}
    )
    assert _started_after(offline_config, epoch, "signal").exit_code == 4
    # new start, side ok
    write_fresh_status(offline_config, started=new)
    result = _started_after(offline_config, epoch, "signal")
    assert result.exit_code == 0, result.output
    # new start, side down
    write_fresh_status(
        offline_config, started=new, sides={"telegram": True, "signal": False}
    )
    assert _started_after(offline_config, epoch, "signal").exit_code == 1
    # without --started-after, a stopped bridge stays a failure (1)
    write_fresh_status(offline_config, running=False)
    assert invoke(offline_config, "health", "--quick").exit_code == 1
