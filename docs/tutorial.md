# Tutorial

This tutorial bridges a family's Telegram group with their Signal group, then adds a second pair for the neighborhood, switches off reactions there and links users for mentions. All IDs, numbers and names are made up.

The starting point:

- the stack is installed as in [Installation](getting-started/installation.md)
- the bot `@family_bridge_bot` is admin in the Telegram groups "Family" and "Neighbors" ([Telegram setup](getting-started/telegram-setup.md))
- the Signal account `+4915112345678` is registered and a member of the Signal groups "Family" and "Neighbors" ([Signal setup](getting-started/signal-setup.md))

## 1. Find the IDs

The Telegram chat IDs, with the bridge stopped and a fresh message sent in each group:

```bash
just compose stop bridge
just tgsb telegram chats
```

```text
            Chats in pending updates
┏━━━━━━━━━━━━━━━━┳━━━━━━━━━━━━┳━━━━━━━━━━━┓
┃ Chat ID        ┃ Type       ┃ Title     ┃
┡━━━━━━━━━━━━━━━━╇━━━━━━━━━━━━╇━━━━━━━━━━━┩
│ -1001234567890 │ supergroup │ Family    │
│ -1009876543210 │ supergroup │ Neighbors │
└────────────────┴────────────┴───────────┘
```

The Signal group IDs:

```bash
just tgsb signal groups
```

```text
                           Signal groups
┏━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━┳━━━━━━━━━━━┳━━━━━━━━━┓
┃ Group ID                                     ┃ Name      ┃ Members ┃
┡━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━╇━━━━━━━━━━━╇━━━━━━━━━┩
│ QUJDREVGR0hJSktMTU5PUFFSU1RVVldYWVowMTIzNDU= │ Family    │       6 │
│ WllYV1ZVVFNSUVBPTk1MS0pJSEdGRURDQkEwMTIzNDU= │ Neighbors │      14 │
└──────────────────────────────────────────────┴───────────┴─────────┘
```

## 2. Bridge the family groups

```bash
just tgsb pairs add family --telegram-chat-id -1001234567890 --signal-group-id QUJDREVGR0hJSktMTU5PUFFSU1RVVldYWVowMTIzNDU= --check
just tgsb pairs remove example
just run
```

```text
Added pair family
Restart the bridge to apply the change (just restart).
Removed pair example
The running bridge stops forwarding this pair within about 30 seconds.
```

`just run` starts the stopped bridge with the new config.

## 3. What forwarded messages look like

Every forwarded message comes from the bridge account and starts with the sender's name in bold. In these examples, Alice and Bob write on Telegram, Carol and Dave on Signal.

A text message, written by Alice on Telegram:

```text
Telegram (Alice):   Who's coming on Sunday?
Signal (bridge):    Alice: Who's coming on Sunday?
```

A reply, written by Carol on Signal, arrives as a native reply to the forwarded message on Telegram:

```text
Telegram (bridge):  Carol: Me! I'll bring a cake.
                    ↳ in reply to: Alice: Who's coming on Sunday?
```

If the replied-to message is unknown to the bridge, e.g. older than 30 days, a short quote replaces the native reply:

```text
Telegram (bridge):  Carol:
                    ↪ Does anyone still have the photos from the wedding?
                    Yes, I'll send them tonight
```

A reaction 👍 from Carol on Signal is set natively by the bot on Telegram. A reaction 🦄, which bots cannot set on Telegram, arrives as a reply, and so do reactions of further members to the same message, since the bot can show only one:

```text
Telegram (bridge):  Carol reacted with 🦄 (emulated: reaction not supported here)
```

A poll created by Bob on Telegram:

```text
Signal (bridge):    Bob: 📊 Poll: Sunday lunch?
                    1. Pizza
                    2. Barbecue
                    (emulated: poll not supported here)
```

A location shared by Alice on Telegram:

```text
Signal (bridge):    Alice: 📍 Location
                    https://www.openstreetmap.org/?mlat=52.520008&mlon=13.404954#map=17/52.520008/13.404954
                    (emulated: location not supported here)
```

A 150 MB video sent by Dave on Signal, above the size limit:

```text
Telegram (bridge):  Dave: Our holiday!
                    [file too large to forward: holiday.mp4 (150.0 MB)]
```

See [Content mapping](guide/content-mapping.md) for all content types.

## 4. Add a second pair without reactions

The neighborhood group wants the bridge, but no reactions. Switch them off when adding the pair:

```bash
just tgsb pairs add neighbors --telegram-chat-id -1009876543210 --signal-group-id WllYV1ZVVFNSUVBPTk1MS0pJSEdGRURDQkEwMTIzNDU= --disable reactions --check
just restart
just tgsb pairs list
```

```text
                                   Group pairs
┏━━━━━━━━━━━┳━━━━━━━━━┳━━━━━━━━━━━━━━━━┳━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━┳━━━━━━━━━━━┓
┃ Name      ┃ Enabled ┃ Telegram chat  ┃ Signal group                                 ┃ Disabled  ┃
┡━━━━━━━━━━━╇━━━━━━━━━╇━━━━━━━━━━━━━━━━╇━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━╇━━━━━━━━━━━┩
│ family    │ yes     │ -1001234567890 │ QUJDREVGR0hJSktMTU5PUFFSU1RVVldYWVowMTIzNDU= │ -         │
│ neighbors │ yes     │ -1009876543210 │ WllYV1ZVVFNSUVBPTk1MS0pJSEdGRURDQkEwMTIzNDU= │ reactions │
└───────────┴─────────┴────────────────┴──────────────────────────────────────────────┴───────────┘
```

The config file now has this entry:

```toml
[[pairs]]
name = "neighbors"
telegram_chat_id = -1009876543210
signal_group_id = "WllYV1ZVVFNSUVBPTk1MS0pJSEdGRURDQkEwMTIzNDU="
enabled = true

[pairs.forward]
reactions = false
```

To switch reactions off for the existing `family` pair later:

```bash
just tgsb pairs set family --disable reactions
just restart
```

## 5. Link users for mentions

Alice is on both platforms. Without a link, a mention of her on Telegram arrives on Signal as plain text `@Alice`. Once linked, it becomes a native Signal mention, which notifies her.

The bridge learns users from their messages. After Alice wrote in both groups:

```bash
just tgsb users list
```

```text
                                       Known users
┏━━━━━━━━━━┳━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━┳━━━━━━━━━━━━━┳━━━━━━━━━━━━━━━━┳━━━━━━━━━━━┓
┃ Platform ┃ User ID                              ┃ Name        ┃ Username       ┃ Linked to ┃
┡━━━━━━━━━━╇━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━╇━━━━━━━━━━━━━╇━━━━━━━━━━━━━━━━╇━━━━━━━━━━━┩
│ signal   │ 4f1b2c3d-1111-4222-8333-944455556666 │ Alice Smith │                │           │
│ telegram │ 123456789                            │ Alice       │ alice_smith    │           │
└──────────┴──────────────────────────────────────┴─────────────┴────────────────┴───────────┘
```

Link her Telegram user ID with her Signal UUID:

```bash
just tgsb users link 123456789 4f1b2c3d-1111-4222-8333-944455556666
```

Her phone number works as well, e.g. `+4917012345678`; the CLI then looks up the UUID via `signal-cli`.

```text
Linked Telegram user 123456789 and 4f1b2c3d-1111-4222-8333-944455556666
```

Now Bob's message on Telegram

```text
Telegram (Bob):     @alice_smith can you pick up grandma?
```

arrives on Signal as

```text
Signal (bridge):    Bob: @Alice Smith can you pick up grandma?
```

with a native mention of Alice. Links work in both directions and apply to all pairs.

## 6. Check the status

```bash
just tgsb status
```

```text
Bridge running (version 0.1.0, pid 7), status updated 11 s ago
  signal: ok - signal-cli 0.14.10
  telegram: ok - @family_bridge_bot
                     Pairs
┏━━━━━━━━━━━┳━━━━━━━━━┳━━━━━━━┳━━━━━━━━┳━━━━━━━━━━━━┓
┃ Pair      ┃ Enabled ┃ State ┃ Queued ┃ Last error ┃
┡━━━━━━━━━━━╇━━━━━━━━━╇━━━━━━━╇━━━━━━━━╇━━━━━━━━━━━━┩
│ family    │ yes     │ ok    │ 0      │            │
│ neighbors │ yes     │ ok    │ 0      │            │
└───────────┴─────────┴───────┴────────┴────────────┘
Counters: duplicates=2, filtered=3, forwarded=148, received=153
```

If someone removes the bot from the Neighbors group, the pair becomes *degraded*. The family pair keeps working, and the bridge resumes the neighbors pair by itself once the bot is back:

```text
Degraded pairs: 1
  pair neighbors degraded (signal->telegram) since 2026-12-03T18:22:05+00:00: chat unavailable: Forbidden: bot was kicked from the supergroup chat
```

For monitoring, `just tgsb health` exits with code 0 when everything is fine, 1 when the bridge or a side is down and 6 when a pair is degraded. See [Upgrades, backups and rollback](guide/operations.md) for running the bridge long term.
