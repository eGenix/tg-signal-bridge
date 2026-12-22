# Configuration

With the bot in the Telegram group and the Signal account in the Signal group, you have everything for the first group pair:

| Data | From | Goes into |
| --- | --- | --- |
| Bot token | @BotFather | `TELEGRAM_BOT_TOKEN` in `.env` |
| Telegram chat ID | `just tgsb telegram chats` | `telegram_chat_id` of the pair |
| Signal number | your dedicated number | `[signal] account`, via `just tgsb config set-account` |
| Signal group ID | `just tgsb signal groups` | `signal_group_id` of the pair |

## Add the group pair

```bash
just tgsb pairs add family --telegram-chat-id -1001234567890 --signal-group-id QUJDREVGR0hJSktMTU5PUFFSU1RVVldYWVowMTIzNDU= --check
```

```text
Added pair family
Restart the bridge to apply the change (just restart).
```

With `--check`, the pair is only added if the bot is admin in the Telegram group and the Signal account is a member of the Signal group.

Now remove the placeholder pair from the example config and restart the bridge, which picks up new pairs only at startup:

```bash
just tgsb pairs remove example
just restart
```

## Check everything

```bash
just tgsb config validate
just tgsb telegram check
just tgsb status
```

```text
Bridge running (version 0.1.0, pid 7), status updated 4 s ago
  signal: ok - signal-cli 0.14.10
  telegram: ok - @family_bridge_bot
                     Pairs
┏━━━━━━━━┳━━━━━━━━━┳━━━━━━━┳━━━━━━━━┳━━━━━━━━━━━━┓
┃ Pair   ┃ Enabled ┃ State ┃ Queued ┃ Last error ┃
┡━━━━━━━━╇━━━━━━━━━╇━━━━━━━╇━━━━━━━━╇━━━━━━━━━━━━┩
│ family │ yes     │ ok    │ 0      │            │
└────────┴─────────┴───────┴────────┴────────────┘
```

Send a message in either group; it shows up on the other side within seconds. The [Tutorial](../tutorial.md) shows what forwarded messages look like.

## The config file

`tgsb config init` writes a commented example to `/config/bridge.toml`. A minimal working config looks like this:

```toml
[signal]
account = "+4915112345678"

[[pairs]]
name = "family"
telegram_chat_id = -1001234567890
signal_group_id = "QUJDREVGR0hJSktMTU5PUFFSU1RVVldYWVowMTIzNDU="
enabled = true
```

All other options have defaults:

- `[bridge]` sets the database and media paths, the retention of the message map (30 days), the media size limit (100 MB, while `[signal] max_attachment_size_mb` limits Signal attachments to 25 MB) and the retry horizon (60 minutes).
- `[telegram]` sets how long the bridge waits for the parts of an album (1.5 seconds). The bot token is never part of the config file.
- `[signal]` sets the account and how to reach the `signal-cli` daemon. The defaults match the compose setup.
- each `[[pairs]]` entry maps one Telegram chat to one Signal group. An optional `[pairs.forward]` table switches off content types for that pair, e.g. `reactions = false` (`tgsb pairs set`).

The [Configuration reference](../reference/configuration.md) describes every option. Show the effective config, including all defaults, with:

```bash
just tgsb config show
```

## Editing the config file

The helper CLI covers the pairs (`tgsb pairs ...`) and the Signal account (`tgsb config set-account`). For the other options, edit the file. It lives in `docker/state/bridge-config/`, which only UID `10001` can read, so copy it out through a container, edit it and copy it back:

```bash
just compose run --rm -T --entrypoint cat bridge /config/bridge.toml > bridge.toml
"${EDITOR:-vi}" bridge.toml
just compose run --rm -T --entrypoint sh bridge -c 'umask 077 && cat > /config/bridge.toml' < bridge.toml
rm bridge.toml
just tgsb config validate
just restart
```

Keep the comments if you like: the helper CLI preserves them when it changes the file. Avoid running CLI commands which change the config while you edit your copy, since copying it back overwrites their changes.

The running bridge applies removed and disabled pairs within about 30 seconds and keeps its current pairs if the file is invalid; everything else needs `just restart`. See [Config changes](../guide/operations.md#config-changes).
