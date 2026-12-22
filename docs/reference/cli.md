# CLI reference

The helper CLI `tgsb` is the entry point of the bridge image. Run it in a one-off bridge container with `just tgsb ...`, which shares the state directories and the network with the running stack:

```bash
just tgsb pairs list
```

See [Using the helper CLI](../guide/cli.md) for a task oriented overview.

## Global options

```text
tgsb [--config PATH] [--log-level LEVEL] [--debug] [--version] COMMAND [ARGS]...
```

| Option | Description |
| --- | --- |
| `--config`, `-c` PATH | Config file. Default: `TGSB_CONFIG` or `/config/bridge.toml`. |
| `--log-level` LEVEL | `TRACE`, `DEBUG`, `INFO`, `WARNING` or `ERROR`. Default: `TGSB_LOG_LEVEL`, else `WARNING` for helper commands and `INFO` for `run`. |
| `--debug` | Same as `--log-level DEBUG`; also shows tracebacks of errors. |
| `--version` | Show the version and exit. |
| `--help` | Show help for any command, e.g. `tgsb pairs add --help`. |

Commands with a `--json` option print machine readable JSON to stdout instead of tables.

Secrets can be passed on stdin instead of the command line, which keeps them out of the shell history: use `-` for the verification code, the captcha and the challenge token, and leave out the PINs to get a hidden prompt.

## Exit codes

| Code | Meaning |
| --- | --- |
| 0 | Success |
| 1 | Failure: a check failed, the bridge is not running or unhealthy, nothing found |
| 2 | Usage or argument error, e.g. a missing argument, an invalid ID, an unknown pair, a name or chat already used by another pair |
| 3 | Config file error, e.g. missing or invalid file, locked by another process, `TELEGRAM_BOT_TOKEN` not set |
| 4 | Service unavailable: Telegram or `signal-cli` not reachable. For `health --quick --only/--started-after`: not checked yet |
| 5 | Request rejected, e.g. invalid bot token, `signal-cli` RPC error, wrong verification code, captcha required |
| 6 | Degraded pairs (`health` without `--quick` only) |

These are not Nagios plugin semantics. Errors go to stderr with a short hint:

```text
Error: invalid argument: unknown pair 'nope'
Hint: see `tgsb pairs list`
```

The commands in the hints start with `TGSB_COMMAND`, which the compose setup sets to `just tgsb` (see [Environment variables](configuration.md#environment-variables)).

## Running

### `tgsb run`

Run the bridge until `SIGTERM` or `SIGINT`. This is the container's default command. Needs `TELEGRAM_BOT_TOKEN`. Writes the status file `status.json` next to the database every 30 seconds, which `status` and `health` read.

### `tgsb health`

Check the bridge health.

| Option | Description |
| --- | --- |
| `--quick` | Only evaluate the status file: fast, no network access. Used as container health check. |
| `--only` `telegram`\|`signal` | With `--quick`: check the status file freshness and this side only, which must have been checked healthy since the bridge started. Other sides and degraded pairs are ignored. |
| `--started-after` EPOCH | With `--quick`: the bridge must have started after this time (seconds since the epoch), e.g. the restart time of an upgrade. |
| `--json` | Output JSON. |
| `--max-age` SECONDS | Maximum status file age, at least 1. Default: `120`. |

The quick check fails if the status file is missing, invalid or stale, the bridge is not running or a side was recorded as unhealthy. Sides which were not checked yet pass, so a freshly started container is not reported unhealthy. The full check also checks the bot token and the `signal-cli` daemon and account live.

Exit codes:

| Code | Meaning |
| --- | --- |
| 0 | Healthy; with `--quick` also with degraded pairs |
| 1 | Unhealthy: bridge not running, status file missing, invalid or stale, side down, config error |
| 2 | Usage error |
| 4 | Not checked yet: the `--only` side was not checked since the bridge started, or the bridge did not start after `--started-after` |
| 6 | Degraded pairs (full check only) |

```text
OK   status: bridge running, status 12 s old
OK   telegram: @family_bridge_bot
OK   signal: signal-cli 0.14.10
WARN pair neighbors degraded (telegram->signal) since 2026-12-03T18:22:05+00:00: chat unavailable: not a member of the group
```

### `tgsb status`

Show the bridge status: sides, pairs with their state, queued messages and last errors, event counters and database statistics. Degraded pairs are also shown from a stale status file, marked "(stale)". Options: `--json`. Exit code `1` if the bridge is not running or unhealthy.

### `tgsb version`

Show the version, e.g. `tgsb 0.1.0`.

## `tgsb config`

Commands which change the config file take a lock on it, so that concurrent edits, e.g. by the bridge following a group migration, are not lost. If another process holds the lock, the command prints `waiting for config lock…` and gives up after 30 seconds with exit code `3`.

### `tgsb config init`

Write an example config file to edit. Option `--force` overwrites an existing file; without it, an existing file is an error (exit code `3`).

### `tgsb config set-account NUMBER`

Set `[signal] account` to NUMBER (E.164 format, e.g. `+4915112345678`). Restart the bridge afterwards.

### `tgsb config validate`

Validate the config file and print a summary. Warns if `TELEGRAM_BOT_TOKEN` is not set.

```text
Config OK: 2 pair(s), 2 enabled, Signal account +4915112345678
```

### `tgsb config show`

Show the effective config as TOML, including defaults. Secrets are not shown; a comment says whether `TELEGRAM_BOT_TOKEN` is set. Options: `--json` prints `{"config": {...}, "telegram_token_set": true}`.

## `tgsb pairs`

Changes to pairs are written to the config file, keeping its comments. The running bridge applies removals and disables by itself within about 30 seconds; all other changes need a restart (`just restart`). Each command prints which of the two applies.

### `tgsb pairs list`

List the configured pairs with their IDs and disabled content types. Options: `--json`.

### `tgsb pairs add NAME`

Add a pair.

| Option | Description |
| --- | --- |
| `--telegram-chat-id` ID | Telegram chat ID, required. See `telegram chats`. |
| `--signal-group-id` ID | Signal group ID, required. See `signal groups`. |
| `--disable` TYPE | Content type not to forward: `text`, `media`, `stickers`, `reactions`, `edits`, `deletions`, `polls`, `locations` or `contacts`. Can be repeated. |
| `--disabled` | Add the pair disabled. |
| `--check` | Check first that the bot is admin in the Telegram chat and the Signal account is in the Signal group. The pair is only added if both checks pass (exit code `1` otherwise). |

A name, chat or group already used by another pair is an argument error (exit code `2`).

```bash
tgsb pairs add family --telegram-chat-id -1001234567890 \
    --signal-group-id QUJDREVGR0hJSktMTU5PUFFSU1RVVldYWVowMTIzNDU= --check
```

### `tgsb pairs set NAME`

Change which content types a pair forwards. Options `--enable` TYPE and `--disable` TYPE, each repeatable; at least one is required.

```bash
tgsb pairs set family --disable reactions --disable stickers
tgsb pairs set family --enable stickers
```

### `tgsb pairs remove NAME`

Remove a pair. The running bridge stops forwarding it within about 30 seconds.

### `tgsb pairs enable NAME`, `tgsb pairs disable NAME`

Enable or disable a pair. A disabled pair stays in the config; its messages are ignored. Disabling applies within about 30 seconds, enabling needs a restart.

Unknown pair names are an argument error (exit code `2`) for all `pairs` commands.

## `tgsb telegram`

### `tgsb telegram check`

Check the bot token, the privacy mode and the bot's rights in the chats of all pairs: admin status, permission to delete messages and access to all messages. Options: `--json`. Exit code `1` if problems were found.

```text
Bot @family_bridge_bot (Family Bridge, id 7012345678)
Privacy mode: disabled
                       Configured chats
┏━━━━━━━━┳━━━━━━━━━━━━━━━━┳━━━━━━━━━━━━━━┳━━━━━━━┳━━━━━━━━┳━━━━━━━━━━┓
┃ Pair   ┃ Chat           ┃ Title        ┃ Admin ┃ Delete ┃ Read all ┃
┡━━━━━━━━╇━━━━━━━━━━━━━━━━╇━━━━━━━━━━━━━━╇━━━━━━━╇━━━━━━━━╇━━━━━━━━━━┩
│ family │ -1001234567890 │ Family       │ yes   │ yes    │ yes      │
└────────┴────────────────┴──────────────┴───────┴────────┴──────────┘
All checks passed.
```

### `tgsb telegram chats`

List the chats found in the bot's pending updates, with their IDs. Send a message in the group first, so the bot gets an update from it. Telegram keeps pending updates for 24 hours; only the first 100 are read.

The updates are not confirmed, so the bridge still forwards them later. Telegram allows only one consumer of updates, so the command refuses to run while the bridge is running, i.e. while its status file is fresh (up to 120 seconds after a crash). Options: `--json`, `--force` (list anyway; the running bridge's polling may then be delayed by up to 60 seconds).

## `tgsb signal`

### `tgsb signal register NUMBER`

Step 1 of the registration: request a verification code for NUMBER (E.164 format). Warns if NUMBER differs from `[signal] account`.

| Option | Description |
| --- | --- |
| `--captcha` TOKEN | Captcha token, `signalcaptcha://...`; `-` reads it from stdin. |
| `--voice` | Get the code by voice call instead of SMS. |

If Signal asks for a captcha, the command explains how to get one and exits with code `5`. See [Signal setup](../getting-started/signal-setup.md#register-the-account).

### `tgsb signal verify NUMBER CODE`

Step 2 of the registration: verify the code from the SMS or call; `-` reads it from stdin. Dashes in the code are ignored.

A new number needs no PIN. The PIN is only needed if the number still has a registration lock from an earlier registration: Signal then rejects the code, the command prompts for the PIN of that lock without echo and sends the code again. Without a terminal, the command fails with exit code 5 instead; pass the PIN with option `--pin` PIN then, keeping in mind that a PIN on the command line ends up in the shell history and is visible in the process list. `signal-cli` ignores a PIN for a number without registration lock, so set a PIN with `tgsb signal set-pin` afterwards.

### `tgsb signal set-pin [PIN]`

Set the Signal PIN and enable the registration lock. Without PIN, the command prompts for it twice without echo. At least 4 characters.

### `tgsb signal set-profile --name NAME`

Set the profile name of the Signal account, which group members see as sender of forwarded messages.

### `tgsb signal join LINK`

Join a Signal group via an invite link, which must start with `https://signal.group/`. If the group requires admin approval, the command reports that the join was requested.

### `tgsb signal challenge [TOKEN] [CAPTCHA]`

Solve a Signal rate limit challenge (`PROOF_REQUIRED`). TOKEN is the challenge token from the bridge log, CAPTCHA the `signalcaptcha://...` link from [signalcaptchas.org/challenge/generate.html](https://signalcaptchas.org/challenge/generate.html). Missing values are prompted after printing instructions; `-` reads a value from stdin. Exit code `5` if `signal-cli` rejects the challenge. See [Signal rate limit challenges](../guide/operations.md#signal-rate-limit-challenges).

### `tgsb signal groups`

List the Signal groups of the account with ID, name and member count. Options: `--json`.

### `tgsb signal status`

Show the `signal-cli` version and whether the configured account is registered. Options: `--json`. Exit code `1` if the account is not registered.

## `tgsb users`

User links map a Telegram user to a Signal user, so that mentions become native mentions on the other side.

### `tgsb users list`

List the users the bridge has seen, with their IDs, and the links. Phone numbers are masked. Options: `--json`.

### `tgsb users link TELEGRAM_USER_ID SIGNAL_USER`

Link a Telegram user (numeric ID) and a Signal user, given as UUID or phone number. Replaces earlier links of both users. Signal users are stored by UUID; a phone number is resolved to the UUID via `signal-cli`, which has to be reachable for this. Exit code `1` if the number is not registered with Signal.

### `tgsb users unlink USER`

Remove the links of a user, given as Telegram user ID, Signal UUID or phone number (resolved like for `users link`). Exit code `1` if there is no link.

## `tgsb db`

The read-only commands `status`, `users list` and `db stats` never create or migrate the database.

### `tgsb db cleanup`

Delete message map entries and processed event IDs older than the retention period. The bridge does this once a day by itself. Option `--retention-days` N (2 to 3650) overrides `[bridge] retention_days`.

### `tgsb db stats`

Show the number of rows per database table. Options: `--json`.
