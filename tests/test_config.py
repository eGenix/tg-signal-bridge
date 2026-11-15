"""Tests for the configuration module."""

import errno
import logging
import os
import stat
import tomllib
from pathlib import Path

import pytest
from pydantic import ValidationError

from tg_signal_bridge import config as config_module
from tg_signal_bridge.config import (
    EXAMPLE_CONFIG,
    BridgeSettings,
    Config,
    ConfigFile,
    ForwardConfig,
    PairConfig,
    SignalSettings,
    TelegramSettings,
    default_config_path,
    load_config,
    telegram_token,
    write_example_config,
)
from tg_signal_bridge.model import ConfigError, ContentType, Platform

GROUP_A = "QUJDREVGR0hJSktMTU5PUFFSU1RVVldYWVowMTIzNDU="
GROUP_B = "WllYV1ZVVFNSUVBPTk1MS0pJSEdGRURDQkEwMTIzNDU="

MINIMAL = f"""\
# top comment
[signal]
account = "+4912345678"   # bridge number

[[pairs]]
name = "family"
telegram_chat_id = -1001234567890
signal_group_id = "{GROUP_A}"
"""


def write(path: Path, text: str) -> Path:
    """Write `text` to `path` and return the path."""
    path.write_text(text, encoding="utf-8")
    return path


def make_pair(name: str = "work", chat_id: int = -100999, group: str = GROUP_B):
    """Return a `PairConfig` for tests."""
    return PairConfig(name=name, telegram_chat_id=chat_id, signal_group_id=group)


### Models


def test_minimal_config_defaults(tmp_path):
    """A minimal config gets all documented defaults."""
    config = load_config(write(tmp_path / "c.toml", MINIMAL))
    assert config.bridge.database == Path("/data/bridge.sqlite3")
    assert config.bridge.retention_days == 30
    assert config.bridge.media_dir == Path("/data/media")
    assert config.bridge.max_media_size_mb == 100
    assert config.bridge.retry_horizon_minutes == 60
    assert config.telegram.album_delay == 1.5
    assert config.signal.account == "+4912345678"
    assert config.signal.rpc_host == "signal-cli"
    assert config.signal.rpc_port == 7583
    assert config.signal.max_attachment_size_mb == 25
    pair = config.pairs[0]
    assert pair.name == "family"
    assert pair.telegram_chat_id == -1001234567890
    assert pair.enabled is True
    assert pair.enabled_types() == set(ContentType)


def test_forward_config_matches_content_types():
    """`ForwardConfig` has exactly one flag per `ContentType`."""
    assert set(ForwardConfig.model_fields) == {ct.value for ct in ContentType}


def test_enabled_types_respects_flags():
    """Disabled content types are not part of `enabled_types()`."""
    pair = PairConfig(
        name="p",
        telegram_chat_id=-1,
        signal_group_id=GROUP_A,
        forward=ForwardConfig(reactions=False, polls=False),
    )
    assert pair.enabled_types() == set(ContentType) - {
        ContentType.REACTIONS,
        ContentType.POLLS,
    }


def test_pair_for_lookup():
    """`pair_for` finds enabled pairs by platform and chat ID."""
    config = Config(
        signal=SignalSettings(account="+4912345678"),
        pairs=[
            make_pair("a", -1, GROUP_A),
            PairConfig(
                name="b", telegram_chat_id=-2, signal_group_id=GROUP_B, enabled=False
            ),
        ],
    )
    assert config.pair_for(Platform.TELEGRAM, "-1").name == "a"
    assert config.pair_for(Platform.SIGNAL, GROUP_A).name == "a"
    assert config.pair_for(Platform.TELEGRAM, "-2") is None
    assert config.pair_for(Platform.SIGNAL, GROUP_B) is None
    assert config.pair_for(Platform.TELEGRAM, "-3") is None


@pytest.mark.parametrize(
    ("pairs", "message"),
    [
        ([make_pair("a", -1, GROUP_A), make_pair("a", -2, GROUP_B)], "name"),
        ([make_pair("a", -1, GROUP_A), make_pair("b", -1, GROUP_B)], "-1"),
        ([make_pair("a", -1, GROUP_A), make_pair("b", -2, GROUP_A)], GROUP_A),
    ],
)
def test_duplicate_pairs_rejected(pairs, message):
    """Pair names and chats must be unique."""
    with pytest.raises(ValueError, match=message):
        Config(signal=SignalSettings(account="+4912345678"), pairs=pairs)


def test_validate_pairs_raises_config_error():
    """`validate_pairs()` reports problems introduced after construction."""
    config = Config(
        signal=SignalSettings(account="+4912345678"), pairs=[make_pair("a")]
    )
    config.validate_pairs()
    config.pairs.append(make_pair("a", -5, GROUP_A))
    with pytest.raises(ConfigError, match="duplicate pair name"):
        config.validate_pairs()


SIGNAL = '[signal]\naccount = "+4912345678"\n'


@pytest.mark.parametrize(
    ("text", "location"),
    [
        (SIGNAL + "[bridge]\nunknown = 1\n", "bridge.unknown"),
        (SIGNAL + "[bridge]\nretention_days = 0\n", "bridge.retention_days"),
        (SIGNAL + "[bridge]\nretention_days = 1\n", "bridge.retention_days"),
        (SIGNAL + "[bridge]\nretention_days = 3651\n", "bridge.retention_days"),
        (
            SIGNAL + "[bridge]\nretry_horizon_minutes = 0\n",
            "bridge.retry_horizon_minutes",
        ),
        (SIGNAL + '[bridge]\nretention_days = "x"\n', "bridge.retention_days"),
        (SIGNAL + "rpc_port = 70000\n", "signal.rpc_port"),
        (SIGNAL + "[telegram]\nalbum_delay = -1\n", "telegram.album_delay"),
        (SIGNAL + "[telegram]\nalbum_delay = true\n", "telegram.album_delay"),
        ("extra = true\n" + SIGNAL, "extra"),
    ],
)
def test_invalid_values_report_location(tmp_path, text, location):
    """Validation errors name the file and the offending key."""
    path = write(tmp_path / "c.toml", text)
    with pytest.raises(ConfigError) as info:
        load_config(path)
    assert location in str(info.value)
    assert str(path) in str(info.value)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("name", '""'),
        ("name", '"bad name!"'),
        ("telegram_chat_id", "0"),
        ("telegram_chat_id", "1234"),
        ("telegram_chat_id", '"-100"'),
        ("telegram_chat_id", "true"),
        ("signal_group_id", '"not base64!"'),
        ("enabled", '"yes"'),
    ],
)
def test_invalid_pair_fields(tmp_path, field, value):
    """Invalid pair fields are rejected with the pair index in the message."""
    lines = []
    for line in MINIMAL.splitlines():
        if line.startswith(f"{field} ="):
            continue
        lines.append(line)
    lines.append(f"{field} = {value}")
    path = write(tmp_path / "c.toml", "\n".join(lines) + "\n")
    with pytest.raises(ConfigError, match=rf"pairs\[0\]\.{field}"):
        load_config(path)


def test_retention_and_album_delay_bounds():
    """Valid edge values are accepted; integer album delays are fine."""
    assert BridgeSettings(retention_days=2).retention_days == 2
    assert BridgeSettings(retention_days=3650).retention_days == 3650
    assert TelegramSettings(album_delay=2).album_delay == 2.0


@pytest.mark.parametrize(
    ("value", "normalized"),
    [
        (GROUP_A, GROUP_A),
        (GROUP_A.rstrip("="), GROUP_A),
        ("QUJD", "QUJD"),
        ("QUI", "QUI="),
        ("QQ", "QQ=="),
    ],
)
def test_signal_group_id_padding(value, normalized):
    """Signal group IDs get their base64 padding normalized."""
    pair = PairConfig(name="p", telegram_chat_id=-1, signal_group_id=value)
    assert pair.signal_group_id == normalized


@pytest.mark.parametrize("value", ["QUJDR", "QUJD=", "QUI==="])
def test_signal_group_id_invalid_base64(value):
    """Group IDs which are not valid base64 are rejected."""
    with pytest.raises(ValueError):
        PairConfig(name="p", telegram_chat_id=-1, signal_group_id=value)


def test_pair_for_matches_normalized_group_id():
    """An unpadded group ID in the config matches padded IDs from Signal."""
    config = Config(
        signal=SignalSettings(account="+4912345678"),
        pairs=[make_pair("a", -1, GROUP_A.rstrip("="))],
    )
    assert config.pair_for(Platform.SIGNAL, GROUP_A).name == "a"


def test_invalid_signal_account():
    """The Signal account has to be a phone number in E.164 format."""
    with pytest.raises(ValueError):
        SignalSettings(account="012345")


def test_missing_file(tmp_path):
    """A missing file gives a readable `ConfigError`."""
    with pytest.raises(ConfigError, match="not found"):
        load_config(tmp_path / "missing.toml")


def test_toml_syntax_error(tmp_path):
    """TOML syntax errors are reported as `ConfigError`."""
    path = write(tmp_path / "c.toml", "[bridge\n")
    with pytest.raises(ConfigError, match="TOML"):
        load_config(path)


def test_missing_signal_section(tmp_path):
    """The Signal section is required."""
    path = write(tmp_path / "c.toml", "[bridge]\n")
    with pytest.raises(ConfigError, match="signal"):
        load_config(path)


def test_settings_constructors():
    """The settings models can be constructed directly."""
    settings = BridgeSettings(database=Path("x.db"), media_dir=Path("m"))
    assert settings.database == Path("x.db")
    assert TelegramSettings(album_delay=0).album_delay == 0


### Example config


def test_example_config_is_valid(tmp_path):
    """The example config parses, validates and is commented."""
    path = tmp_path / "example.toml"
    write_example_config(path)
    config = load_config(path)
    assert config.pairs
    assert path.read_text(encoding="utf-8") == EXAMPLE_CONFIG
    assert EXAMPLE_CONFIG.count("#") > 10
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    # The example documents every key of the schema
    data = tomllib.loads(EXAMPLE_CONFIG)
    assert set(data["bridge"]) == set(BridgeSettings.model_fields)
    assert set(data["signal"]) == set(SignalSettings.model_fields)
    assert set(data["telegram"]) == set(TelegramSettings.model_fields)
    assert set(data["pairs"][0]["forward"]) == set(ForwardConfig.model_fields)


def test_write_example_config_no_overwrite(tmp_path):
    """An existing file is not overwritten unless asked to."""
    path = write(tmp_path / "c.toml", "keep")
    with pytest.raises(ConfigError, match="exists"):
        write_example_config(path)
    assert path.read_text(encoding="utf-8") == "keep"
    write_example_config(path, overwrite=True)
    assert path.read_text(encoding="utf-8") == EXAMPLE_CONFIG


### Environment


def test_default_config_path(monkeypatch):
    """`TGSB_CONFIG` overrides the default config path."""
    monkeypatch.delenv("TGSB_CONFIG", raising=False)
    assert default_config_path() == Path("/config/bridge.toml")
    monkeypatch.setenv("TGSB_CONFIG", "/tmp/x.toml")
    assert default_config_path() == Path("/tmp/x.toml")


def test_telegram_token(monkeypatch):
    """The bot token comes from the environment."""
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", " 123:abc ")
    assert telegram_token() == "123:abc"
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "")
    with pytest.raises(ConfigError, match="TELEGRAM_BOT_TOKEN"):
        telegram_token()
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN")
    with pytest.raises(ConfigError, match="TELEGRAM_BOT_TOKEN"):
        telegram_token()


### ConfigFile editor


def test_config_file_add_pair_preserves_comments(tmp_path):
    """Adding a pair keeps existing comments and writes a valid file."""
    path = write(tmp_path / "c.toml", MINIMAL)
    cf = ConfigFile(path)
    cf.load()
    cf.add_pair(
        PairConfig(
            name="work",
            telegram_chat_id=-100999,
            signal_group_id=GROUP_B,
            forward=ForwardConfig(stickers=False),
        )
    )
    assert [p.name for p in cf.config.pairs] == ["family", "work"]
    cf.save()
    text = path.read_text(encoding="utf-8")
    assert "# top comment" in text
    assert "# bridge number" in text
    config = load_config(path)
    assert config.pairs[1].name == "work"
    assert ContentType.STICKERS not in config.pairs[1].enabled_types()
    # Only non-default forward flags are written
    data = tomllib.loads(text)
    assert data["pairs"][1]["forward"] == {"stickers": False}
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_config_file_add_duplicate_rejected(tmp_path):
    """Adding a conflicting pair fails and leaves the document unchanged."""
    path = write(tmp_path / "c.toml", MINIMAL)
    cf = ConfigFile(path)
    cf.load()
    with pytest.raises(ConfigError, match="duplicate"):
        cf.add_pair(make_pair("family"))
    with pytest.raises(ConfigError, match="-1001234567890"):
        cf.add_pair(make_pair("other", -1001234567890))
    assert [p.name for p in cf.config.pairs] == ["family"]


def test_config_file_add_first_pair(tmp_path):
    """A pair can be added to a config without any pairs."""
    path = write(tmp_path / "c.toml", '[signal]\naccount = "+4912345678"\n')
    cf = ConfigFile(path)
    assert cf.load().pairs == []
    cf.add_pair(make_pair())
    cf.save()
    assert load_config(path).pairs[0].name == "work"
    # All forward flags at their defaults: no forward table at all
    data = tomllib.loads(path.read_text(encoding="utf-8"))
    assert "forward" not in data["pairs"][0]
    assert "[pairs.forward]" not in path.read_text(encoding="utf-8")


def test_config_file_remove_pair(tmp_path):
    """Pairs can be removed by name; unknown names fail."""
    path = write(tmp_path / "c.toml", MINIMAL)
    cf = ConfigFile(path)
    cf.load()
    cf.add_pair(make_pair())
    cf.remove_pair("family")
    assert [p.name for p in cf.config.pairs] == ["work"]
    with pytest.raises(ConfigError, match="unknown"):
        cf.remove_pair("family")
    cf.save()
    assert [p.name for p in load_config(path).pairs] == ["work"]
    assert "# top comment" in path.read_text(encoding="utf-8")


def test_config_file_remove_last_pair_and_add_again(tmp_path):
    """Removing the last pair drops the key; adding a pair works again."""
    path = write(tmp_path / "c.toml", MINIMAL)
    cf = ConfigFile(path)
    cf.load()
    cf.remove_pair("family")
    cf.save()
    text = path.read_text(encoding="utf-8")
    assert "pairs" not in text
    assert load_config(path).pairs == []
    cf = ConfigFile(path)
    cf.load()
    cf.add_pair(make_pair())
    cf.save()
    assert [p.name for p in load_config(path).pairs] == ["work"]


def test_config_file_add_pair_to_empty_array(tmp_path):
    """An existing `pairs = []` gets replaced by an array of tables."""
    path = write(
        tmp_path / "c.toml", 'pairs = []\n\n[signal]\naccount = "+4912345678"\n'
    )
    cf = ConfigFile(path)
    cf.load()
    cf.add_pair(make_pair())
    cf.save()
    assert [p.name for p in load_config(path).pairs] == ["work"]
    assert "pairs = []" not in path.read_text(encoding="utf-8")


def test_config_file_set_pair_forward(tmp_path):
    """Content switches can be changed; only non-default flags are written."""
    path = write(tmp_path / "c.toml", MINIMAL)
    cf = ConfigFile(path)
    cf.load()
    changed = cf.set_pair_forward(
        "family", {ContentType.REACTIONS: False, "polls": False}
    )
    assert changed is True
    cf.save()
    data = tomllib.loads(path.read_text(encoding="utf-8"))
    assert data["pairs"][0]["forward"] == {"reactions": False, "polls": False}
    assert "# top comment" in path.read_text(encoding="utf-8")
    # no change
    assert cf.set_pair_forward("family", {"polls": False}) is False
    # back to the default: the flag (and the empty table) disappears
    assert cf.set_pair_forward("family", {"reactions": True, "polls": True})
    cf.save()
    data = tomllib.loads(path.read_text(encoding="utf-8"))
    assert "forward" not in data["pairs"][0]
    assert load_config(path).pairs[0].enabled_types() == set(ContentType)


def test_config_file_set_pair_forward_errors(tmp_path):
    """Unknown pairs and content types are rejected."""
    path = write(tmp_path / "c.toml", MINIMAL)
    cf = ConfigFile(path)
    cf.load()
    with pytest.raises(ConfigError, match="unknown pair"):
        cf.set_pair_forward("nope", {"text": False})
    with pytest.raises(ConfigError, match="unknown content type"):
        cf.set_pair_forward("family", {"gifs": False})


def test_config_file_set_signal_account(tmp_path):
    """The Signal account can be changed; invalid numbers are rejected."""
    path = write(tmp_path / "c.toml", MINIMAL)
    cf = ConfigFile(path)
    cf.load()
    assert cf.set_signal_account("+4915100000009") is True
    assert cf.set_signal_account("+4915100000009") is False
    with pytest.raises(ConfigError, match="account"):
        cf.set_signal_account("0151")
    cf.save()
    assert load_config(path).signal.account == "+4915100000009"
    assert "# bridge number" in path.read_text(encoding="utf-8")


COMMENTED = f"""\
[signal]
account = "+4912345678"

# first pair
[[pairs]]
name = "a"
telegram_chat_id = -1001
signal_group_id = "{GROUP_A}"
[pairs.forward]
text = false

# second pair comment
[[pairs]]
name = "b"
telegram_chat_id = -1002
signal_group_id = "{GROUP_B}"

# third pair comment
[[pairs]]
name = "c"
telegram_chat_id = -1003
signal_group_id = "QUJDREVGR0hJSktMTU5PUFFSU1RVVldYWVowMTIzNDY="
"""


@pytest.mark.parametrize(
    ("name", "kept", "dropped"),
    [
        ("a", ["# second pair comment", "# third pair comment"], "# first pair"),
        ("b", ["# first pair", "# third pair comment"], "# second pair comment"),
        ("c", ["# first pair", "# second pair comment"], "# third pair comment"),
    ],
)
def test_config_file_remove_pair_keeps_comments_of_others(
    tmp_path, name, kept, dropped
):
    """Comments of the other pairs survive; the removed pair's comment goes."""
    path = write(tmp_path / "c.toml", COMMENTED)
    cf = ConfigFile(path)
    cf.load()
    cf.remove_pair(name)
    cf.save()
    text = path.read_text(encoding="utf-8")
    for comment in kept:
        assert comment in text
    assert dropped not in text
    names = [p.name for p in load_config(path).pairs]
    assert names == [n for n in "abc" if n != name]
    # each kept comment still precedes its own pair
    for comment, pair in (
        ("# second pair comment", "b"),
        ("# third pair comment", "c"),
    ):
        if comment in kept:
            after = text.split(comment, 1)[1]
            assert after.lstrip().startswith(f'[[pairs]]\nname = "{pair}"')


def test_config_file_set_pair_enabled_placement(tmp_path):
    """`enabled` is written with the pair's keys, not into a sub table."""
    path = write(tmp_path / "c.toml", COMMENTED)
    cf = ConfigFile(path)
    cf.load()
    cf.set_pair_enabled("a", False)
    cf.save()
    text = path.read_text(encoding="utf-8")
    pair_a = text.split('name = "a"', 1)[1].split("[pairs.forward]", 1)[0]
    assert "enabled = false" in pair_a
    assert load_config(path).pairs[0].forward.text is False


def test_config_file_locked_rereads_and_saves(tmp_path):
    """A stale instance editing under the lock keeps a concurrent removal."""
    path = write(tmp_path / "c.toml", MINIMAL)
    stale = ConfigFile(path)
    stale.load()
    stale.add_pair(make_pair())  # unsaved change, discarded by locked()
    other = ConfigFile(path)
    with other.locked():
        other.remove_pair("family")
    assert load_config(path).pairs == []
    # the stale instance migrates a chat: the removed pair must not return
    with stale.locked():
        assert stale.replace_telegram_chat_id(-1001234567890, -1009) is False
    assert load_config(path).pairs == []
    lock = tmp_path / "c.toml.lock"
    assert stat.S_IMODE(lock.stat().st_mode) == 0o600


def test_config_file_locked_no_save_on_error(tmp_path):
    """Changes are not saved if the block raises."""
    path = write(tmp_path / "c.toml", MINIMAL)
    cf = ConfigFile(path)
    with pytest.raises(RuntimeError), cf.locked():
        cf.remove_pair("family")
        raise RuntimeError("boom")
    assert [p.name for p in load_config(path).pairs] == ["family"]


def test_config_file_locked_is_exclusive(tmp_path):
    """A second locker waits until the first one is done."""
    import fcntl

    path = write(tmp_path / "c.toml", MINIMAL)
    cf = ConfigFile(path)
    with cf.locked():
        fd = os.open(tmp_path / "c.toml.lock", os.O_RDWR)
        try:
            with pytest.raises(BlockingIOError):
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        finally:
            os.close(fd)
    fd = os.open(tmp_path / "c.toml.lock", os.O_RDWR)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    finally:
        os.close(fd)


def test_config_file_locked_timeout(tmp_path):
    """With a timeout, a held lock raises ConfigError after the timeout."""
    import fcntl
    import time

    path = write(tmp_path / "c.toml", MINIMAL)
    lock = tmp_path / "c.toml.lock"
    fd = os.open(lock, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        start = time.monotonic()
        with pytest.raises(ConfigError, match="locked by another process"):
            with ConfigFile(path).locked(timeout=0.2):
                pass
        assert 0.15 <= time.monotonic() - start < 2
    finally:
        os.close(fd)
    # free again: the timeout variant gets the lock
    cf = ConfigFile(path)
    with cf.locked(timeout=0.2):
        cf.remove_pair("family")
    assert load_config(path).pairs == []


def test_config_file_locked_timeout_message_and_notice(tmp_path):
    """The timeout message names the file; `on_wait` is called once."""
    import fcntl

    path = write(tmp_path / "c.toml", MINIMAL)
    fd = os.open(tmp_path / "c.toml.lock", os.O_RDWR | os.O_CREAT, 0o600)
    calls = []
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        with pytest.raises(ConfigError, match=str(path.resolve())):
            with ConfigFile(path).locked(
                timeout=0.3, on_wait=lambda: calls.append(1), wait_notice=0.1
            ):
                pass
    finally:
        os.close(fd)
    assert calls == [1]


def test_config_file_lock_path_resolved(tmp_path):
    """The lock file lives next to the resolved config file (symlinks)."""
    real_dir = tmp_path / "real"
    real_dir.mkdir()
    real = write(real_dir / "c.toml", MINIMAL)
    link = tmp_path / "link.toml"
    link.symlink_to(real)
    with ConfigFile(link).locked():
        pass
    assert (real_dir / "c.toml.lock").exists()
    assert not (tmp_path / "link.toml.lock").exists()


def test_config_file_lock_refuses_symlink_and_fixes_mode(tmp_path):
    """A symlinked lock file is refused; a lax mode is fixed to 0600."""
    path = write(tmp_path / "c.toml", MINIMAL)
    lock = tmp_path / "c.toml.lock"
    lock.touch(mode=0o644)
    os.chmod(lock, 0o644)
    with ConfigFile(path).locked():
        pass
    assert stat.S_IMODE(lock.stat().st_mode) == 0o600
    lock.unlink()
    target = tmp_path / "elsewhere"
    target.touch()
    lock.symlink_to(target)
    with pytest.raises(ConfigError, match="lock"):
        with ConfigFile(path).locked():
            pass


def test_signal_max_attachment_size_capped():
    """Signal attachments are capped at 50 MB (JVM heap of signal-cli)."""
    assert SignalSettings(account="+4912345678", max_attachment_size_mb=50)
    with pytest.raises(ValidationError):
        SignalSettings(account="+4912345678", max_attachment_size_mb=51)


def test_config_file_locked_unchanged_not_rewritten(tmp_path):
    """Without changes the file is not rewritten."""
    path = write(tmp_path / "c.toml", MINIMAL)
    before = path.stat().st_mtime_ns
    cf = ConfigFile(path)
    with cf.locked() as config:
        assert config.pairs[0].name == "family"
    assert path.stat().st_mtime_ns == before


def test_config_file_set_pair_enabled(tmp_path):
    """Pairs can be enabled and disabled by name; unknown names fail."""
    path = write(tmp_path / "c.toml", MINIMAL)
    cf = ConfigFile(path)
    cf.load()
    assert cf.set_pair_enabled("family", False) is True
    assert cf.config.pairs[0].enabled is False
    # no change: returns False
    assert cf.set_pair_enabled("family", False) is False
    with pytest.raises(ConfigError, match="unknown"):
        cf.set_pair_enabled("nope", True)
    cf.save()
    assert load_config(path).pairs[0].enabled is False
    assert "# bridge number" in path.read_text(encoding="utf-8")
    cf.set_pair_enabled("family", True)
    cf.save()
    assert load_config(path).pairs[0].enabled is True


def test_config_file_replace_telegram_chat_id(tmp_path):
    """Chat migrations update the matching pair only."""
    path = write(tmp_path / "c.toml", MINIMAL)
    cf = ConfigFile(path)
    cf.load()
    assert cf.replace_telegram_chat_id(-1001234567890, -1009) is True
    assert cf.replace_telegram_chat_id(-555, -556) is False
    cf.save()
    assert load_config(path).pairs[0].telegram_chat_id == -1009


def test_config_file_requires_load(tmp_path):
    """Using the editor before `load()` is an error."""
    cf = ConfigFile(write(tmp_path / "c.toml", MINIMAL))
    with pytest.raises(ConfigError, match="load"):
        cf.add_pair(make_pair())


def test_config_file_load_invalid(tmp_path):
    """Loading an invalid file raises `ConfigError`."""
    cf = ConfigFile(write(tmp_path / "c.toml", "[signal]\naccount = 1\n"))
    with pytest.raises(ConfigError, match="signal.account"):
        cf.load()


def test_config_file_save_is_atomic(tmp_path):
    """Saving replaces the file and leaves no temp files behind."""
    path = write(tmp_path / "c.toml", MINIMAL)
    os.chmod(path, 0o644)
    cf = ConfigFile(path)
    cf.load()
    cf.save()
    assert sorted(p.name for p in tmp_path.iterdir()) == ["c.toml"]
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_save_through_symlink(tmp_path):
    """Saving via a symlink updates the target and keeps the link."""
    target = write(tmp_path / "real.toml", MINIMAL)
    link = tmp_path / "link.toml"
    link.symlink_to(target)
    cf = ConfigFile(link)
    cf.load()
    cf.add_pair(make_pair())
    cf.save()
    assert link.is_symlink()
    assert [p.name for p in load_config(target).pairs] == ["family", "work"]
    assert sorted(p.name for p in tmp_path.iterdir()) == ["link.toml", "real.toml"]


def test_save_falls_back_on_ebusy(tmp_path, monkeypatch, caplog):
    """A bind-mounted file (EBUSY on replace) is written in place."""
    path = write(tmp_path / "c.toml", MINIMAL)
    cf = ConfigFile(path)
    cf.load()
    cf.add_pair(make_pair())

    def busy_replace(src, dst):
        """Fail like a rename onto a bind-mounted file."""
        raise OSError(errno.EBUSY, "Device or resource busy")

    monkeypatch.setattr(config_module.os, "replace", busy_replace)
    with caplog.at_level(logging.WARNING, logger="tg_signal_bridge.config"):
        cf.save()
    monkeypatch.undo()
    assert "in place" in caplog.text
    assert [p.name for p in load_config(path).pairs] == ["family", "work"]
    assert sorted(p.name for p in tmp_path.iterdir()) == ["c.toml"]
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_save_other_replace_errors_propagate(tmp_path, monkeypatch):
    """Other errors on replace are not hidden and leave no temp file."""
    path = write(tmp_path / "c.toml", MINIMAL)
    cf = ConfigFile(path)
    cf.load()

    def failing_replace(src, dst):
        """Fail with a permission error."""
        raise OSError(errno.EACCES, "Permission denied")

    monkeypatch.setattr(config_module.os, "replace", failing_replace)
    with pytest.raises(PermissionError):
        cf.save()
    monkeypatch.undo()
    assert sorted(p.name for p in tmp_path.iterdir()) == ["c.toml"]


def test_save_preserves_owner_as_root(tmp_path, monkeypatch):
    """Running as root, the original owner and group are kept."""
    path = write(tmp_path / "c.toml", MINIMAL)
    original = path.stat()
    calls = []
    monkeypatch.setattr(config_module.os, "geteuid", lambda: 0)
    monkeypatch.setattr(
        config_module.os, "chown", lambda p, uid, gid: calls.append((uid, gid))
    )
    cf = ConfigFile(path)
    cf.load()
    cf.save()
    assert calls == [(original.st_uid, original.st_gid)]


def test_save_does_not_chown_as_user(tmp_path, monkeypatch):
    """Without root rights, no chown is attempted."""
    path = write(tmp_path / "c.toml", MINIMAL)
    calls = []
    monkeypatch.setattr(config_module.os, "geteuid", lambda: 1000)
    monkeypatch.setattr(config_module.os, "chown", lambda *args: calls.append(args))
    cf = ConfigFile(path)
    cf.load()
    cf.save()
    assert calls == []
