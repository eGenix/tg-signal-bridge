# Changelog

All notable changes to this project are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

## [0.1.0] - Unreleased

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

[Unreleased]: https://github.com/egenix/tg-signal-bridge/compare/v0.1.0...HEAD
[0.1.0]: https://github.com/egenix/tg-signal-bridge/releases/tag/v0.1.0
