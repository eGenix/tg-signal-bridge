# Security policy

## Supported versions

Security fixes are made for the latest release only. Please keep the bridge and its `signal-cli` image up to date.

## Reporting a vulnerability

Please report vulnerabilities privately via [GitHub security advisories](https://github.com/egenix/tg-signal-bridge/security/advisories/new) instead of opening a public issue.

Include:

- a description of the issue and its impact
- steps to reproduce, if possible
- the affected version

You should receive a first response within a week. Once a fix is available, the advisory is published together with a new release.

## Security model

### Bridging exposes Signal content to Telegram

Signal groups are end-to-end encrypted, Telegram groups are not. Every message the bridge forwards from Signal ends up on Telegram's servers, readable by Telegram and by anyone with access to the Telegram group. The same applies to media, reactions and member display names.

Members of a bridged Signal group should know about this and agree to it before a group pair is set up.

### Secrets

These items give full control over the bridge accounts and must be protected:

- the Telegram bot token (environment variable, never in the config file)
- the `signal-cli` data directory, which holds the identity keys of the bridge's Signal account
- backups of the `signal-cli` data directory and the database

Keep them out of the repository, restrict their file permissions, and store backups encrypted. The `signal-cli` JSON-RPC port is only reachable inside the Docker Compose network and should never be published.

### Stored data

The database stores message IDs, user IDs and display names needed for replies, edits, reactions and mentions. It does not store message content. Message map entries expire after a configurable retention period (30 days by default).

### Forwarding scope

The bridge only forwards between configured group pairs. Messages from other chats and groups are ignored and logged.
