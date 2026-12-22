# Installation

This page explains the installation in detail. For the short path through the whole setup, see [Getting started](index.md).

## Requirements

- A Linux host on AMD64 (x86-64) with Docker and the Docker Compose plugin; the images are built for `linux/amd64` only
- [just](https://just.systems/), which runs the recipes used throughout these docs, and `flock` (from util-linux)
- git
- A Telegram account to create the bot with
- A dedicated phone number for the bridge's Signal account, which can receive an SMS or a voice call
- About 2 GB of RAM: the containers are limited to 1.25 GB (`signal-cli`, including up to 512 MB of received attachments in RAM) and 512 MB (bridge)

## Overview

The setup takes these steps:

1. Install the project, create the state directories, `.env` and the config file (this page)
2. [Create the Telegram bot](telegram-setup.md) and add it to your groups
3. [Register the Signal account](signal-setup.md) and add it to your groups
4. [Configure the group pairs](configuration.md) and start the bridge

## Get the project

```bash
git clone https://github.com/egenix/tg-signal-bridge.git
cd tg-signal-bridge
```

## Get the images

The bridge runs two container images. By default, it uses the images published on the GitHub container registry:

| Image | Contents | Tags |
| --- | --- | --- |
| [`ghcr.io/egenix/tg-signal-bridge`](https://github.com/egenix/tg-signal-bridge/pkgs/container/tg-signal-bridge) | the bridge and the `tgsb` CLI | bridge version (`0.4.0`), minor version (`0.4`), `latest` (newest release), `main` and `sha-<commit>` (development builds) |
| [`ghcr.io/egenix/tg-signal-bridge-signal-cli`](https://github.com/egenix/tg-signal-bridge/pkgs/container/tg-signal-bridge-signal-cli) | `signal-cli`, built from the pinned release | `signal-cli` version (`0.14.11`), `latest` (newest build from `main`) |

`docker-compose.yml` pins both images: the bridge image to the version of your checkout, the `signal-cli` image to the version pinned in `docker/signal-cli/signal-cli.version`. Pull them with:

```bash
just docker-pull
```

`docker compose up` also pulls an image if it is missing. The images are built by a GitHub Actions workflow and come with build provenance and an SBOM attestation. See [Container images](../development.md#container-images) for how and when they are built.

### Building the images locally

Instead of pulling the published images, you can build them yourself. This is needed for the [`signal-cli` upgrade script](../guide/operations.md#upgrading-signal-cli), which builds each new `signal-cli` version itself and keeps the previous image for rollbacks. Local builds are switched on by this line in `.env`, which `just setup` creates (see [below](#create-env-and-the-config-file)); it is in `.env.example` already, commented out:

```bash
COMPOSE_FILE=docker-compose.yml:docker-compose.local.yml
```

Then build the images:

```bash
just docker-build
```

This builds two images:

- `tg-signal-bridge/bridge:<version>`, the bridge and the `tgsb` CLI
- `tg-signal-bridge/signal-cli:current`, built from the pinned `signal-cli` release, whose checksum is verified during the build

In this mode, both services have `pull_policy: never`: the images are always built locally and `docker compose pull` never fetches them. `docker compose up` builds an image only if it is missing, so after updating the code run `just docker-build` before `just run`.

`COMPOSE_FILE` uses paths relative to the project directory, so run plain `docker compose` commands from there. The recipes and the upgrade script do this for you.

The base images are pinned by digest in both cases.

## Create the state directories

All persistent state lives in three directories under `docker/state/`, which are bind-mounted into the containers (see [Services and state](#services-and-state)). The containers run as UID/GID `10001`, so create the directories owned by that user, readable only by it:

```bash
sudo install -d -o 10001 -g 10001 -m 0700 \
    docker/state/signal-data docker/state/bridge-data docker/state/bridge-config
```

Docker never creates them for you: a directory created by Docker would belong to `root`, and the services could not write to it. Starting the stack without them fails with "bind source path does not exist". `just setup` checks them and prints the command above if one is missing or has the wrong owner.

`docker/state/` is ignored by git and kept out of the image builds.

## Create `.env` and the config file

```bash
just setup
```

```text
Created .env from .env.example; set TELEGRAM_BOT_TOKEN in it
Wrote example config to /config/bridge.toml
Edit it, then check it with `just tgsb config validate`.
```

`just setup` creates `.env` with mode `0600` from `.env.example` and writes an example config file into `docker/state/bridge-config/`. It leaves both alone if they exist, so running it again is safe.

`.env` holds the secrets and is read by the bridge container:

```bash title=".env"
# Telegram bot token from @BotFather (secret)
TELEGRAM_BOT_TOKEN=123456789:replace-with-your-bot-token

# Log level: TRACE, DEBUG, INFO, WARNING, ERROR
TGSB_LOG_LEVEL=INFO
```

It also holds the `COMPOSE_FILE` line which switches on [local image builds](#building-the-images-locally), commented out by default.

You get the bot token in the [Telegram setup](telegram-setup.md). Note that `docker compose config` and `docker inspect` show these values, including the token.

The example config contains a placeholder pair called `example`, which you replace with your own pairs later. You set the Signal account number during the [Signal setup](signal-setup.md#set-the-account-in-the-config).

## Services and state

`docker-compose.yml` defines two services:

| Service | Purpose | Limits |
| --- | --- | --- |
| `signal-cli` | `signal-cli` JSON-RPC daemon, reachable only inside the compose network on port 7583 | 1.25 GB RAM, 1 CPU, 256 processes |
| `bridge` | The bridge (`tgsb run`), starts once `signal-cli` is healthy | 512 MB RAM, 1 CPU, 128 processes |

All persistent state lives in bind-mounted directories under `docker/state/`:

| Directory | Mount | Content |
| --- | --- | --- |
| `docker/state/signal-data` | `/var/lib/signal-cli` in `signal-cli` | Signal account data and identity keys (secret) |
| `docker/state/bridge-data` | `/data` in `bridge` | SQLite database, status file, temporary media |
| `docker/state/bridge-config` | `/config` in `bridge` | `bridge.toml` |

The files belong to UID `10001` and are only readable by it, so on the host use `sudo` to look at them. Keep the directories on a local file system; the database needs working file locking.

Received Signal attachments are kept in a 512 MB RAM-only `tmpfs` in the `signal-cli` container until the bridge fetches them, and deleted after 15 minutes at the latest (about 20 minutes at worst). The `tmpfs` counts against the container's memory limit, so it has to be well above [`max_attachment_size_mb`](../reference/configuration.md#signal) times the number of attachments arriving at once.

### No swap

Neither container may use swap (`memswap_limit` equals `mem_limit`), so what they hold in RAM, e.g. the decrypted attachments in the `tmpfs` and the keys loaded by `signal-cli`, never gets swapped out to disk. (The state directories are on disk anyway, see [Services and state](#services-and-state).) This needs a kernel which can limit swap for containers. If it cannot, Docker lets the containers swap anyway and prints this warning on `just run`:

```text
Your kernel does not support swap limit capabilities or the cgroup is not mounted. Memory limited without swap.
```

`docker info` then also warns "No swap limit support". You have two options:

- Switch on swap accounting in the kernel, which keeps the containers off swap. With cgroup v1 (`docker info` shows `Cgroup Version: 1`), add `swapaccount=1` to the kernel command line, e.g. to `GRUB_CMDLINE_LINUX` in `/etc/default/grub`, run `sudo update-grub` and reboot. With cgroup v2, swap limits work with most kernels; if not, check that the kernel command line has no `swapaccount=0`. Some virtual servers, e.g. on LXC or OpenVZ, cannot do this at all.
- Accept that the containers may swap, and silence the warning by putting this line into `.env`:

    ```bash title=".env"
    TGSB_MEMSWAP_LIMIT=-1
    ```

    On a host without swap limit support, this only removes the warning: Docker does the same without it. Never set it on a host with swap limit support, where it allows unlimited swap. If the host has no swap at all (`swapon --show` prints nothing), nothing can end up in swap either way.

If you raise `mem_limit` in an override file, e.g. in `docker-compose.local.yml`, raise `memswap_limit` along with it: Docker refuses to create a container whose `memswap_limit` is below its `mem_limit`.

## Useful recipes

| Recipe | Does |
| --- | --- |
| `just setup` | Check the state directories, create `.env` and the example config |
| `just docker-pull` | Pull the published images |
| `just docker-build` | Build the images locally (with local builds switched on) |
| `just signal-start` | Start only `signal-cli` and wait until it is healthy, e.g. for the Signal registration |
| `just run` | Start the stack in the background |
| `just restart` | Restart the bridge, e.g. to apply config changes |
| `just down` | Stop and remove the containers, keeping the state directories |
| `just logs [SERVICE]` | Follow the logs |
| `just tgsb ARGS` | Run the helper CLI |
| `just compose ARGS` | Run any `docker compose` command, e.g. `just compose ps` |
| `just status` | Show versions, service health and recent backups |

`just setup`, `signal-start`, `run`, `restart`, `down`, `docker-pull` and `docker-build` share the lock file `.deploy.lock` with the upgrade script, so they wait for a running upgrade to finish. Run the recipes and the upgrade script as the same user, which needs write access to the project directory.

Plain `docker compose` commands work as well. The recipes additionally take the deploy lock and, for local builds, tag the bridge image with the project version and record the pinned `signal-cli` version as image labels.

Next: [Telegram setup](telegram-setup.md).
