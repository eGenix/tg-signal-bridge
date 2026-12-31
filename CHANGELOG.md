# Changelog

All notable changes to this project are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

## [0.5.1] - 2026-12-31

### Changed

- Reactions to expired or unknown messages are now logged at INFO level, like replies and deletions, instead of only at DEBUG level

## [0.5.0] - 2026-12-22

### Added

- Project logo, shown in the README, on the documentation home page and as logo and favicon of the documentation site
- Trademark notice for Telegram and Signal in the README and the documentation

### Changed

- The README and the documentation home page are titled "Telegram - Signal Bridge"

### Fixed

- Replies from Telegram showed an empty quote on Signal: the bridge now sends the text of the replied-to message along

## [0.4.0] - 2026-12-22

### Added

- `/delete` command on Telegram: replying to a message with it deletes the message on Telegram and its copies on Signal; allowed for the sender and for admins with the right to delete messages
- Getting started page with the shortest path through the whole setup
- Guide for moving the bridge to a new server
- Guide for bridging several groups with one bridge
- `just signal-start` recipe, which starts only `signal-cli`, e.g. for the Signal registration
- `TGSB_COMMAND` environment variable for the command shown in the hints of the CLI and the log; the compose setup sets it to `just tgsb`

### Changed

- `tgsb signal verify` no longer asks for a PIN up front: it only prompts for one if Signal reports a registration lock from an earlier registration. A PIN given for a new number was silently ignored by `signal-cli`
- The hints of the upgrade script name the `just` recipes
- The containers no longer use swap (`memswap_limit` equals `mem_limit`), so keys and decrypted attachments in RAM are never swapped out; on hosts without swap limit support, `TGSB_MEMSWAP_LIMIT=-1` in `.env` silences Docker's swap limit warning

## [0.3.0] - 2026-12-22

### Changed

- Update `signal-cli` to 0.14.11
- Keep all persistent state in bind-mounted directories under `docker/state/` instead of named Docker volumes; they have to be created owned by UID/GID 10001 (`just setup` checks them)

### Upgrade notes

- The named volumes `signal-data`, `bridge-data` and `bridge-config` are no longer used, and their content is not migrated. Create the state directories as described in the installation guide. With the published images, a backup made with `just backup` before upgrading can be restored into them with `just signal-rollback --with-data <backup>` (with local builds, this would also roll back the `signal-cli` image).

## [0.2.0] - 2026-12-22

### Added

- Container images published on the GitHub container registry by a new images workflow, on releases, pushes to `main` and manual runs: `ghcr.io/egenix/tg-signal-bridge` and `ghcr.io/egenix/tg-signal-bridge-signal-cli`
- `docker-compose.local.yml` override for locally built images, switched on via `COMPOSE_FILE` in `.env`
- `just docker-pull` recipe

### Changed

- `docker-compose.yml` uses the published images by default, pinned to the bridge version and the pinned `signal-cli` version
- The `signal-cli` image is tagged with the `signal-cli` version instead of the bridge version
- The `signal-cli` upgrade and image rollback commands require local image builds and refuse to run with the published images; with the published images, `rollback --with-data` restores only the data
- The monthly `signal-cli` update pull request also updates the image tag in `docker-compose.yml`

### Upgrade notes

- Existing deployments switch to the published images on the next `just run`, since `just setup` does not change an existing `.env`. To keep building the images locally, e.g. for the `signal-cli` upgrade script and its cron job, add `COMPOSE_FILE=docker-compose.yml:docker-compose.local.yml` to `.env` before restarting.

## [0.1.0] - 2026-12-21

Initial release.

### Added

- Bidirectional bridging between pairs of Telegram groups and Signal groups; one bot, one Signal account and one database serve all pairs
- Forwarding of text (with formatting and mentions), replies, media, reactions, edits and Signal deletions, with the sender's name as prefix
- Emulation of content without a native counterpart, marked with a short note: reactions, polls, locations, contacts and animated stickers
- Placeholders for media above the size limits or not allowed in a chat; view-once media is not forwarded
- Signal disappearing message timers honored on Telegram on a best effort basis
- Per pair content switches and automatic handling of Telegram supergroup upgrades
- Config file changes: removed and disabled pairs apply without a restart; locked, comment preserving edits by the CLI
- SQLite message map and user map with configurable retention (default 30 days), no message content stored
- Duplicate and echo prevention across restarts; Telegram updates confirmed only after forwarding
- Retries with backoff and a configurable retry horizon, preserving the message order per pair; degraded pairs which resume automatically
- Phone numbers masked and bot tokens removed in all logs
- `tgsb` helper CLI for setup and maintenance
    - Signal registration and verification, PIN, profile name, joining groups via invite link, rate limit challenges
    - Telegram bot and group rights checks, listing of visible chats and groups
    - group pair management, Signal account setting, user links for mentions
    - status, health checks, config validation and database cleanup
- Docker Compose deployment: separate bridge and `signal-cli` services, health checks, hardened non-root containers with resource limits, digest-pinned base images, named volumes
- `signal-cli` image built from the pinned release with checksum verification; received attachments kept in RAM and deleted after 15 minutes
- Upgrade script for `signal-cli` with digest and signature verification, backups, rollback (image only or with data) and automatic rollback on failed health checks
- Monthly workflow proposing `signal-cli` updates
- Documentation site

[Unreleased]: https://github.com/egenix/tg-signal-bridge/compare/v0.5.1...HEAD
[0.5.1]: https://github.com/egenix/tg-signal-bridge/compare/v0.5.0...v0.5.1
[0.5.0]: https://github.com/egenix/tg-signal-bridge/compare/v0.4.0...v0.5.0
[0.4.0]: https://github.com/egenix/tg-signal-bridge/compare/v0.3.0...v0.4.0
[0.3.0]: https://github.com/egenix/tg-signal-bridge/compare/v0.2.0...v0.3.0
[0.2.0]: https://github.com/egenix/tg-signal-bridge/compare/v0.1.0...v0.2.0
[0.1.0]: https://github.com/egenix/tg-signal-bridge/releases/tag/v0.1.0
