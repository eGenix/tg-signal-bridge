# Installation

## Requirements

- A Linux host on AMD64 (x86-64) with Docker and the Docker Compose plugin; the `signal-cli` image is built for `linux/amd64` only
- [just](https://just.systems/), which runs the recipes used throughout these docs, and `flock` (from util-linux)
- git
- A Telegram account to create the bot with
- A dedicated phone number for the bridge's Signal account, which can receive an SMS or a voice call
- About 2 GB of RAM: the containers are limited to 1.25 GB (`signal-cli`, including up to 512 MB of received attachments in RAM) and 512 MB (bridge)

## Overview

The setup takes these steps:

1. Install the project, create `.env` and the config file (this page)
2. [Create the Telegram bot](telegram-setup.md) and add it to your groups
3. [Register the Signal account](signal-setup.md) and add it to your groups
4. [Configure the group pairs](configuration.md) and start the bridge

## Get the project

```bash
git clone https://github.com/egenix/tg-signal-bridge.git
cd tg-signal-bridge
```

## Build the images

```bash
just docker-build
```

This builds two images:

- `tg-signal-bridge/bridge:<version>`, the bridge and the `tgsb` CLI
- `tg-signal-bridge/signal-cli:current`, built from the pinned `signal-cli` release, whose checksum is verified during the build

The base images are pinned by digest. Both services have `pull_policy: never`: the images are always built locally and `docker compose pull` never fetches them. `docker compose up` builds an image only if it is missing, so after updating the code run `just docker-build` before `just run`.

## Create `.env` and the config file

```bash
just setup
```

```text
Created .env from .env.example; set TELEGRAM_BOT_TOKEN in it
Wrote example config to /config/bridge.toml
Edit it, then check it with `tgsb config validate`.
```

`just setup` creates `.env` with mode `0600` from `.env.example` and writes an example config file into the `bridge-config` volume. It leaves both alone if they exist, so running it again is safe.

`.env` holds the secrets and is read by the bridge container:

```bash title=".env"
# Telegram bot token from @BotFather (secret)
TELEGRAM_BOT_TOKEN=123456789:replace-with-your-bot-token

# Log level: TRACE, DEBUG, INFO, WARNING, ERROR
TGSB_LOG_LEVEL=INFO
```

You get the bot token in the [Telegram setup](telegram-setup.md). Note that `docker compose config` and `docker inspect` show these values, including the token.

The example config contains a placeholder pair called `example`, which you replace with your own pairs later. You set the Signal account number during the [Signal setup](signal-setup.md#set-the-account-in-the-config).

## Services and volumes

`docker-compose.yml` defines two services:

| Service | Purpose | Limits |
| --- | --- | --- |
| `signal-cli` | `signal-cli` JSON-RPC daemon, reachable only inside the compose network on port 7583 | 1.25 GB RAM, 1 CPU, 256 processes |
| `bridge` | The bridge (`tgsb run`), starts once `signal-cli` is healthy | 512 MB RAM, 1 CPU, 128 processes |

All persistent state lives in named volumes:

| Volume | Mount | Content |
| --- | --- | --- |
| `signal-data` | `/var/lib/signal-cli` in `signal-cli` | Signal account data and identity keys (secret) |
| `bridge-data` | `/data` in `bridge` | SQLite database, status file, temporary media |
| `bridge-config` | `/config` in `bridge` | `bridge.toml` |

Received Signal attachments are kept in a 512 MB RAM-only `tmpfs` in the `signal-cli` container until the bridge fetches them, and deleted after 15 minutes at the latest (about 20 minutes at worst). The `tmpfs` counts against the container's memory limit, so it has to be well above [`max_attachment_size_mb`](../reference/configuration.md#signal) times the number of attachments arriving at once.

## Useful recipes

| Recipe | Does |
| --- | --- |
| `just setup` | Create `.env` and the example config |
| `just run` | Start the stack in the background |
| `just restart` | Restart the bridge, e.g. to apply config changes |
| `just down` | Stop and remove the containers, keeping the volumes |
| `just logs [SERVICE]` | Follow the logs |
| `just tgsb ARGS` | Run the helper CLI |
| `just compose ARGS` | Run any `docker compose` command, e.g. `just compose ps` |
| `just status` | Show versions, service health and recent backups |

`just setup`, `run`, `restart`, `down` and `docker-build` share the lock file `.deploy.lock` with the upgrade script, so they wait for a running upgrade to finish. Run the recipes and the upgrade script as the same user, which needs write access to the project directory.

Plain `docker compose` commands work as well. The recipes additionally tag the bridge image with the project version, record the pinned `signal-cli` version as image labels and take the deploy lock.

Next: [Telegram setup](telegram-setup.md).
