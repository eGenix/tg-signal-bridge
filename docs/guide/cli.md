# Using the helper CLI

`tgsb` helps with setup and maintenance. In a Docker deployment, run it via `just tgsb`, which starts a one-off bridge container with the same state directories, network and environment as the running bridge:

```bash
just tgsb --help
just tgsb pairs list
```

`just tgsb ARGS` is short for `docker compose run --rm bridge ARGS`. It starts `signal-cli` if needed. Every command has `--help`; the [CLI reference](../reference/cli.md) lists all options and exit codes.

## Setup tasks

| Task | Command |
| --- | --- |
| Create the config file | `tgsb config init` (done by `just setup`) |
| Check the config | `tgsb config validate` |
| Check the bot token and the bot's group rights | `tgsb telegram check` |
| Find Telegram chat IDs | `tgsb telegram chats` (bridge stopped) |
| Set the Signal account in the config | `tgsb config set-account NUMBER` |
| Register the Signal account | `tgsb signal register NUMBER`, then `tgsb signal verify NUMBER CODE` |
| Protect the Signal account | `tgsb signal set-pin` |
| Set the bridge's Signal name | `tgsb signal set-profile --name NAME` |
| Join a Signal group via invite link | `tgsb signal join LINK` |
| Find Signal group IDs | `tgsb signal groups` |
| Add a group pair | `tgsb pairs add NAME --telegram-chat-id ID --signal-group-id ID --check` |

The [Getting started](../getting-started/installation.md) pages walk through these in order.

## Managing pairs

```bash
just tgsb pairs list
just tgsb pairs add school --telegram-chat-id -1005550001111 --signal-group-id c2Nob29sZ3JvdXBpZGV4YW1wbGU= --disable stickers
just tgsb pairs set school --enable stickers --disable reactions
just tgsb pairs disable school
just tgsb pairs enable school
just tgsb pairs remove school
```

The running bridge applies removals and disables within about 30 seconds. Additions, enables and changed content switches need a restart; each command tells you which applies:

```bash
just restart
```

## Linking users for mentions

Mentions become native mentions on the other side only for linked users, see [Content mapping](content-mapping.md#mentions). The bridge learns users from their messages, so let each person write at least once, then:

```bash
just tgsb users list
just tgsb users link 123456789 4f1b2c3d-1111-4222-8333-944455556666
just tgsb users link 123456789 +4917012345678    # resolved to the UUID via signal-cli
just tgsb users unlink 123456789
```

## Maintenance tasks

| Task | Command |
| --- | --- |
| Show status, pairs, queues and errors | `tgsb status` |
| Check health | `tgsb health` |
| Check the Signal account | `tgsb signal status` |
| Solve a Signal rate limit challenge | `tgsb signal challenge` |
| Show the config including defaults | `tgsb config show` |
| Purge expired message map entries | `tgsb db cleanup` |
| Show database statistics | `tgsb db stats` |

`signal-cli` upgrades, backups and rollback use the upgrade script instead, see [Upgrades, backups and rollback](operations.md).

## Running outside Docker

`tgsb` also runs directly from a checkout, e.g. for development. Point it to a config file and a reachable `signal-cli` daemon:

```bash
export TELEGRAM_BOT_TOKEN=123456789:replace-with-your-bot-token
uv run tgsb --config ./bridge.toml config validate
```
