# Telegram - Signal Bridge

![tg-signal-bridge logo](assets/images/logo.svg){ width="160" align="right" }

tg-signal-bridge connects Telegram groups with Signal groups, so that members on either side can follow and take part in the same conversation. Messages, replies, media, reactions and edits are forwarded in both directions.

One bridge instance serves any number of *group pairs*. Each pair maps one Telegram group to one Signal group. All pairs share one Telegram bot, one Signal account and one database.

## Features

- Bidirectional forwarding of text with formatting and mentions, replies, media, reactions, edits and deletions (on Telegram with a `/delete` command)
- Sender name prefix on every forwarded message, e.g. **Alice:** Hi all
- Emulation of content without a native counterpart, marked with a short note
    - reactions the other side cannot show become a short reply
    - polls become text listing the question and the options
    - locations become text with an OpenStreetMap link
    - contacts become vCard-like text
    - animated stickers become images or their emoji
- Placeholder messages for media which is too large for the receiving side
- Signal disappearing message timers honored on Telegram on a best effort basis; view-once media stays on Signal
- Several group pairs per instance, with per pair content switches, e.g. no reactions for one pair
- Automatic handling of Telegram group to supergroup upgrades
- No message content at rest: the database only stores message IDs, user IDs and display names
- Duplicate and echo prevention, also across restarts
- Retry with backoff while one side is unavailable, preserving the message order per pair
- `tgsb` helper CLI for setup and maintenance: Signal registration, Telegram rights checks, chat and group discovery, pair management, status and cleanup
- Removed and disabled pairs stop without a restart
- Docker Compose deployment with health checks, non-root containers and a pinned, checksum verified `signal-cli`
- One-command `signal-cli` upgrades with signature verification, backups and automatic rollback

## How it works

```mermaid
flowchart LR
    tg(["Telegram group"])
    api["Telegram Bot API"]
    subgraph bridge ["bridge container"]
        direction LR
        tgs["Telegram side"]
        core["Core router"]
        sgs["Signal side"]
        store[("SQLite store")]
        tgs <--> core <--> sgs
        core --- store
    end
    scli["signal-cli<br/>JSON-RPC daemon"]
    sig(["Signal group"])
    tg <--> api <--> tgs
    sgs <--> scli <--> sig
```

- The **Telegram side** polls the Bot API for updates and sends messages as the bridge bot.
- The **Signal side** talks to `signal-cli`, which runs as a separate container in JSON-RPC daemon mode and is registered as the primary device of a dedicated phone number.
- The **core router** looks up the group pair of each incoming event, drops duplicates and echoes, applies the pair's content switches and forwards the event through an ordered queue per pair and direction.
- The **store** holds the message map (which message on one side belongs to which message on the other side), the user map and the IDs of processed events. The message map is what makes replies, edits, deletions and reactions work across the bridge.

Every forwarded message is posted by the bridge account, so it starts with the original sender's name:

```text
Alice: Dinner is at 7, don't be late!
```

## Privacy notice

!!! warning "Bridging exposes Signal content to Telegram"

    Signal groups are end-to-end encrypted, Telegram groups are not. Everything the bridge forwards from Signal, including media, reactions and display names, ends up on Telegram's servers, readable by Telegram and by everyone in the Telegram group.

    Make sure all members of a Signal group know about this and agree before you bridge it.

See [Security and privacy](guide/security.md) for details.

## Next steps

- [Getting started](getting-started/index.md) walks you through the setup.
- The [Tutorial](tutorial.md) shows a complete example with two group pairs.
- [Bridging several groups](guide/pairs.md) explains how one bridge serves several group pairs.
- [Content mapping](guide/content-mapping.md) explains what gets forwarded and how.
- [Known limitations](guide/known-limitations.md) lists what the bridge cannot do.

## Trademarks

Telegram and Signal are trademarks of their respective owners. tg-signal-bridge is an independent open source project. It is not affiliated with, endorsed by or sponsored by Telegram or Signal, and it uses the unofficial [signal-cli](https://github.com/AsamK/signal-cli) client to connect to Signal.
