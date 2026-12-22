# Configuration reference

The bridge reads its settings from a TOML file, by default `/config/bridge.toml` inside the bridge container (`docker/state/bridge-config/` on the host). Secrets come from environment variables.

Validation is strict:

- unknown keys are errors, so typos do not go unnoticed
- integers and booleans must have the right TOML type, e.g. `rpc_port = "7583"` is rejected
- all problems are reported at once, with their location

```text
invalid config /config/bridge.toml:
  signal.account: String should match pattern '^\+[1-9][0-9]{6,14}$'
  pairs[0].telegram_chat_id: Value error, must be negative (Telegram group chat IDs are)
```

Check a config file with `tgsb config validate`.

## Applying changes

The bridge reads the file at startup and checks it every 30 seconds while running:

- removing or disabling a pair takes effect within about 30 seconds, also for messages already queued
- everything else, e.g. adding or enabling a pair, changing content switches or global options, needs a restart (`just restart`)
- an invalid or unreadable file is logged and ignored: the current pairs keep running

The helper CLI and the bridge itself (after a supergroup upgrade) change the file under a lock, so that their edits do not overwrite each other. A CLI command waits up to 30 seconds for the lock, printing `waiting for config lock…`, and then fails. The file keeps its comments and is always written with mode `0600`.

## Environment variables

| Variable | Default | Description |
| --- | --- | --- |
| `TELEGRAM_BOT_TOKEN` | (required) | Bot token from @BotFather. Secret. |
| `TGSB_CONFIG` | `/config/bridge.toml` | Path of the config file. |
| `TGSB_LOG_LEVEL` | `INFO` | Log level: `TRACE`, `DEBUG`, `INFO`, `WARNING` or `ERROR` (case insensitive). |
| `TGSB_MEMSWAP_LIMIT` | `mem_limit` (no swap) | Read by docker compose, not the bridge: `-1` allows the containers to swap and silences Docker's swap limit warning on hosts without swap limit support, see [No swap](../getting-started/installation.md#no-swap). |
| `TGSB_COMMAND` | `tgsb` | Command shown in the hints of the CLI and the log, e.g. `Next: tgsb signal verify ...`. `docker-compose.yml` sets it to `just tgsb`, so the hints can be copied and pasted on the host. |

Put these into `.env` next to `docker-compose.yml`; `.env.example` is a template. `.env` can also set `COMPOSE_FILE=docker-compose.yml:docker-compose.local.yml`, which docker compose reads itself, to switch to [locally built images](../getting-started/installation.md#building-the-images-locally). The pinned `signal-cli` version does not belong into `.env`, it lives in `docker/signal-cli/signal-cli.version`.

## `[bridge]`

Global options. The whole section is optional.

| Option | Type | Default | Description |
| --- | --- | --- | --- |
| `database` | path | `"/data/bridge.sqlite3"` | SQLite database with message map, user map and processed events. The status file `status.json` is written into the same directory. |
| `retention_days` | integer, 2 to 3650 | `30` | Days after which message map entries expire. Replies, edits, deletions and reactions referring to expired messages cannot be bridged. |
| `media_dir` | path | `"/data/media"` | Temporary directory for media downloads. Files are deleted after forwarding; leftovers are deleted at startup. Use a directory of its own. |
| `max_media_size_mb` | integer > 0 | `100` | Largest media file in MB the bridge downloads. Larger files become a placeholder message. Also caps uploads to Telegram, together with the Bot API's limits (20 MB download, 50 MB upload). |
| `retry_horizon_minutes` | integer, 1 to 720 | `60` | Minutes after receiving a message after which the bridge stops retrying it if it keeps failing temporarily, logs it as failed and skips it. Queued messages of the same pair and direction which are older than the horizon then fail right away. Keep it well below Telegram's 24 hour retention of unconfirmed updates. See [Retries and the retry horizon](../guide/operations.md#retries-and-the-retry-horizon). |

## `[telegram]`

Telegram options. The section is optional; the bot token comes from `TELEGRAM_BOT_TOKEN`.

| Option | Type | Default | Description |
| --- | --- | --- | --- |
| `album_delay` | number, 0 to 60 | `1.5` | Seconds to wait for further parts of a Telegram album before forwarding it as one message. |

## `[signal]`

Signal options. The section is required, since `account` has no default.

| Option | Type | Default | Description |
| --- | --- | --- | --- |
| `account` | string | (required) | Phone number of the bridge's Signal account in international E.164 format, e.g. `"+4915112345678"`. |
| `rpc_host` | string | `"signal-cli"` | Host name of the `signal-cli` JSON-RPC daemon. The default is the compose service name. |
| `rpc_port` | integer, 1 to 65535 | `7583` | TCP port of the daemon. |
| `max_attachment_size_mb` | integer, 1 to 50 | `25` | Largest attachment in MB sent to or received from Signal. Larger files become a placeholder message. Attachments pass base64 encoded through the memory of both the bridge and the `signal-cli` JVM, whose heap is limited, hence the cap. |

## `[[pairs]]`

One entry per bridged group pair. A config without pairs is valid; the bridge then forwards nothing.

| Option | Type | Default | Description |
| --- | --- | --- | --- |
| `name` | string | (required) | Unique name of the pair, 1 to 64 characters from `A-Z`, `a-z`, `0-9`, `_`, `.` and `-`. |
| `telegram_chat_id` | integer < 0 | (required) | Telegram chat ID. Group IDs are negative, supergroup IDs start with `-100`. |
| `signal_group_id` | string | (required) | Signal group ID, base64 encoded, e.g. `"QUJDREVGR0hJSktMTU5PUFFSU1RVVldYWVowMTIzNDU="`. Missing `=` padding is added. |
| `enabled` | boolean | `true` | Set to `false` to pause the pair (`tgsb pairs disable`). Messages for a paused pair are ignored. |
| `forward` | table | all `true` | Content switches, see below. |

Pair rules:

- pair names are unique
- each Telegram chat and each Signal group belongs to at most one pair

When a Telegram basic group gets upgraded to a supergroup, the bridge replaces the old `telegram_chat_id` with the new one in the config file automatically.

### `[pairs.forward]`

Content types to forward in both directions. All default to `true`; list only the ones you want to switch off. `tgsb pairs set` changes them.

| Option | Controls |
| --- | --- |
| `text` | Text messages. With `text = false`, captions of forwarded media are still kept. |
| `media` | Photos, videos, GIFs, audio, voice notes, video notes and files. With `media = false`, the caption is forwarded as text if `text` is on. |
| `stickers` | Stickers. |
| `reactions` | Reactions. |
| `edits` | Edits of text and captions. |
| `deletions` | Deletions: Signal deletions and the `/delete` command on Telegram. |
| `polls` | Polls. |
| `locations` | Locations and venues. |
| `contacts` | Shared contacts. |

Replies are always kept: a forwarded reply stays a reply.

## Example

```toml
[bridge]
database = "/data/bridge.sqlite3"
retention_days = 30
media_dir = "/data/media"
max_media_size_mb = 100
retry_horizon_minutes = 60

[telegram]
album_delay = 1.5

[signal]
account = "+4915112345678"
rpc_host = "signal-cli"
rpc_port = 7583
max_attachment_size_mb = 25

[[pairs]]
name = "family"
telegram_chat_id = -1001234567890
signal_group_id = "QUJDREVGR0hJSktMTU5PUFFSU1RVVldYWVowMTIzNDU="

[[pairs]]
name = "neighbors"
telegram_chat_id = -1009876543210
signal_group_id = "WllYV1ZVVFNSUVBPTk1MS0pJSEdGRURDQkEwMTIzNDU="
enabled = true

[pairs.forward]
reactions = false
stickers = false
```

`[pairs.forward]` belongs to the `[[pairs]]` entry above it, so in this example only `neighbors` skips reactions and stickers.
