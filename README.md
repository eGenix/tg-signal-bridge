<p align="center">
  <img src="docs/assets/images/logo.svg" alt="tg-signal-bridge logo" width="160">
</p>

# Telegram - Signal Bridge

Bridge messages between Telegram groups and Signal groups, in both directions, so that members on either side can follow and take part in the same conversation.

One bridge instance serves any number of group pairs with one Telegram bot, one Signal account (via [signal-cli](https://github.com/AsamK/signal-cli)) and one SQLite database.

**Documentation: <https://egenix.github.io/tg-signal-bridge/>**

## Features

- Forwards text with formatting and mentions, replies, media, reactions, edits and deletions (on Telegram with a `/delete` command)
- Prefixes every forwarded message with the sender's name
- Emulates content without a native counterpart, marked with a short note: reactions, polls, locations, contacts, animated stickers
- Replaces media above the size limits with a placeholder naming the file
- Per pair content switches, e.g. no reactions for one pair
- Follows Telegram group to supergroup upgrades automatically
- Stores no message content: only message IDs, user IDs and display names
- Prevents duplicates and echoes, also across restarts
- Retries with backoff while one side is down, keeping the message order per pair
- `tgsb` helper CLI for Signal registration, Telegram rights checks, chat discovery, pair management, status and cleanup
- Docker Compose deployment with health checks, non-root read-only containers and a checksum verified `signal-cli`
- One-command `signal-cli` upgrades with backups and automatic rollback

> [!WARNING]
> Signal groups are end-to-end encrypted, Telegram groups are not. Bridging exposes Signal group content to Telegram, so make sure all group members agree.

## Quick start

You need an AMD64 Linux host with Docker and the compose plugin, [just](https://just.systems/), a Telegram bot token from [@BotFather](https://t.me/BotFather) and a dedicated phone number for the Signal account.

```bash
git clone https://github.com/egenix/tg-signal-bridge.git
cd tg-signal-bridge
just docker-pull                          # published images from ghcr.io
sudo install -d -o 10001 -g 10001 -m 0700 docker/state/signal-data docker/state/bridge-data docker/state/bridge-config
just setup                                # creates .env (put TELEGRAM_BOT_TOKEN into it) and the config
just tgsb config set-account +4915112345678
just signal-start                         # signal-cli only, for the registration
just tgsb signal register +4915112345678  # then: just tgsb signal verify +4915112345678 CODE
just run
just tgsb pairs add family --telegram-chat-id -1001234567890 --signal-group-id QUJDREVGR0hJSktMTU5PUFFSU1RVVldYWVowMTIzNDU= --check
just tgsb pairs remove example
just restart
```

The images are `ghcr.io/egenix/tg-signal-bridge` and `ghcr.io/egenix/tg-signal-bridge-signal-cli`; you can also build them locally.

[Getting started](https://egenix.github.io/tg-signal-bridge/getting-started/) walks through the setup step by step, and the pages linked from there explain the details, including the bot's privacy mode and admin rights, the Signal captcha and how to find the chat and group IDs.

## Development

Development needs [uv](https://docs.astral.sh/uv/) and [just](https://just.systems/):

```bash
uv sync
just test
just lint
```

See the [development guide](https://egenix.github.io/tg-signal-bridge/development/) and [CONTRIBUTING.md](CONTRIBUTING.md).

## Project links

- Documentation: <https://egenix.github.io/tg-signal-bridge/>
- Changes: [CHANGELOG.md](CHANGELOG.md)
- Contributing: [CONTRIBUTING.md](CONTRIBUTING.md)
- Security policy: [SECURITY.md](SECURITY.md)

## Trademarks

Telegram and Signal are trademarks of their respective owners. tg-signal-bridge is an independent open source project. It is not affiliated with, endorsed by or sponsored by Telegram or Signal, and it uses the unofficial [signal-cli](https://github.com/AsamK/signal-cli) client to connect to Signal.

## License

Copyright © 2026 eGenix.com Software, Skills and Services GmbH, Langenfeld, Germany.

Licensed under the [Apache License 2.0](LICENSE.md).
