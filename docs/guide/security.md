# Security and privacy

## Bridging exposes Signal content to Telegram

Signal groups are end-to-end encrypted, Telegram groups are not. Every message the bridge forwards from Signal ends up on Telegram's servers, readable by Telegram and by everyone in the Telegram group. This includes media, reactions and display names.

Members of a Signal group should know about this and agree to it before you bridge the group. Telegram members should know that their messages are forwarded to Signal as well.

Signal view-once media is not forwarded. Signal disappearing messages are deleted on Telegram on a best effort basis only, and Telegram auto-delete timers do not apply on Signal, see [Content mapping](content-mapping.md#disappearing-messages). Keep disappearing messages off in bridged groups.

## Secrets

These items give full control over the bridge accounts:

| Secret | Where it lives |
| --- | --- |
| Telegram bot token | `TELEGRAM_BOT_TOKEN` in `.env`, never in the config file |
| Signal identity keys | `docker/state/signal-data/` (`signal-cli` data dir) |
| Signal PIN | your password manager |
| Backups | `backups/` next to `docker-compose.yml` |

Recommendations:

- Keep `.env` at mode `0600` and out of version control (`.gitignore` already excludes it).
- Treat backups like the live data: they contain the Signal identity keys, the database and the config. The upgrade script writes them with mode `0600` into `0700` directories. They exclude decrypted media and `signal-cli`'s attachment, avatar and sticker caches. Store copies encrypted.
- `docker compose config` and `docker inspect` show the environment of the bridge container, including the bot token. Keep their output out of tickets and chats.
- Revoke a leaked bot token with `/revoke` in [@BotFather](https://t.me/BotFather) and put the new one into `.env`.
- If the `signal-cli` data leaks, re-register the Signal number to invalidate the old keys.

The bridge removes bot tokens from all its log output, including tracebacks, and masks phone numbers except for their last two digits, e.g. `+********78`. The status file gets the same treatment.

## Stored data

The database holds message IDs, user IDs, usernames, display names and the IDs of processed events. It stores no message content. Message map entries expire after [`retention_days`](../reference/configuration.md#bridge) (default 30).

Downloaded media only lives in a temporary directory while it is being forwarded and is deleted right after delivery. Leftovers from a crash are deleted at the next start. Media from chats which are not part of a pair is never downloaded.

`signal-cli` keeps received attachments in a RAM-only `tmpfs` until the bridge fetches them. The container deletes attachments older than 15 minutes, checking every 5 minutes, so nothing stays there for more than about 20 minutes. The containers may not use swap, so the attachments in the `tmpfs` and the keys in `signal-cli`'s memory are not swapped out to disk, as long as the kernel supports swap limits; see [No swap](../getting-started/installation.md#no-swap). The Signal keys themselves are stored on disk in `docker/state/signal-data`, see [Secrets](#secrets).

The config file and the status file are written with mode `0600`, since they contain chat IDs and error messages.

## Containers

- Both containers run as an unprivileged user (UID 10001) with a read-only root file system, all capabilities dropped and `no-new-privileges` set.
- The `signal-cli` JSON-RPC port is only reachable inside the project's Docker network. It is never published on the host. Keep it that way: anyone who can reach it controls the Signal account.
- The published images are built by a GitHub Actions workflow in this repository, without a build cache, and come with build provenance and an SBOM attestation. `docker-compose.yml` pins them by version tag; if you prefer not to depend on the registry, [build the images locally](../getting-started/installation.md#building-the-images-locally).
- The `signal-cli` image is built from the pinned release tarball, whose SHA-256 checksum is verified during the build. The upgrade script and the update workflow also check the digest GitHub publishes and the release signature against the pinned signing key of the `signal-cli` author (fingerprint `FA10826A74907F9EC6BBB7FC2BA2CD21B5B09570`).
- All base images are pinned by digest.
- Both containers have memory, CPU and process limits.

## Forwarding scope

The bridge only forwards between configured group pairs. Messages from other Telegram chats or Signal groups, and Signal direct messages, are ignored and logged; their media is never downloaded. Still, anyone can add the bot to their Telegram group; only the configured pairs matter. The [`/delete` command](content-mapping.md#deleting-a-message-from-telegram) only works in the groups of enabled pairs, and only for the sender of a message and admins with the right to delete messages, so members cannot use the bot to delete other people's messages. Anonymous admins are the exception: Telegram does not tell the bot who they are, so they may delete any message through the bot, even without the right to delete messages.

## Untrusted input

Every forwarded message is posted by the bridge account, so the name prefix is the only attribution. Names are sanitized so that a crafted name cannot fake a line from another member: control and bidi characters are removed, line breaks become spaces and names are limited to 64 characters. Signal members without a profile name appear as `Signal user ab12` instead of their phone number. Reactions are only bridged if they consist of a single emoji.

## Reporting vulnerabilities

See the [security policy](https://github.com/egenix/tg-signal-bridge/blob/main/SECURITY.md).
