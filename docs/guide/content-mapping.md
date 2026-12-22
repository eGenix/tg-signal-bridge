# Content mapping

This page shows how each kind of content travels across the bridge. Each content type can be switched off per group pair, see [`[pairs.forward]`](../reference/configuration.md#pairsforward).

## Overview

| Content | Telegram → Signal | Signal → Telegram |
| --- | --- | --- |
| Text | native | native |
| Formatting | native, some styles downgraded | native |
| Mentions | native for linked users, else `@Name` text | native for linked users, else `@Name` text |
| Replies | native | native |
| Photos, videos, GIFs, audio, voice notes, files | native | native |
| Video notes (round videos) | sent as video | — |
| Albums | one message with several attachments | media groups |
| Static stickers | image | image |
| Animated and video stickers | static thumbnail, else emoji (emulated) | emoji (emulated) |
| Reactions | native | native if allowed, else emulated |
| Edits of text and captions | native | native |
| Deletions | with the `/delete` command | native |
| Polls | emulated | emulated |
| Locations and venues | emulated | (Signal shares locations as plain text links) |
| Contacts | emulated | emulated (first contact only) |
| View-once media | — | text only, with a note |
| Disappearing message timers | — | honored best effort |
| Poll votes, live location updates, media replacements | not bridged | not bridged |
| Messages from other bots | not bridged | — |
| Signal direct messages | — | not bridged |

*Native* means the receiving side shows the content with its own features. *Emulated* means the content becomes text ending with a short note in parentheses, so readers can tell it apart from text the sender wrote.

## Sender prefix

Every forwarded message starts with the sender's display name in bold:

```text
Alice: Who's bringing the cake?
```

A message with media only gets the name alone as caption, e.g. `Alice:`.

Sender names are sanitized before use: control and bidi characters are removed, line breaks become spaces and names are cut at 64 characters. An empty Telegram name falls back to the username or the user ID.

Signal members without a profile name appear as `Signal user ab12`, with a short code derived from their account; their phone number is never shown.

Telegram messages posted on behalf of a chat, e.g. by anonymous admins or a linked channel, carry the chat's name.

## Text and formatting

Long texts are split, never truncated. Telegram allows 4096 characters per message, so longer texts arrive as several messages. A caption longer than Telegram's 1024 character caption limit is sent as a separate text message right after the media. `signal-cli` sends long texts to Signal as a long-text attachment, which Signal apps show as one message.

Signal supports fewer text styles than Telegram, so some styles are downgraded on the way to Signal:

| Telegram style | On Signal |
| --- | --- |
| bold, italic, strikethrough, spoiler, inline code | same style |
| underline | italic |
| code block | monospace |
| text link | `text (https://example.com)` |
| block quote | lines prefixed with `> ` |

All Signal styles exist on Telegram and are forwarded as is.

## Mentions

Telegram and Signal users cannot mention each other directly. The bridge renders a mention as plain `@Name` text, unless the mentioned user is *linked* to an account on the other side. A linked user gets a native mention of the linked account.

Example: Alice is `@alice` on Telegram and linked to her Signal account. Bob is only on Telegram and not linked.

```text
Telegram:  Carol: @alice @bob see you tomorrow
Signal:    Carol: @Alice Smith @Bob see you tomorrow
                  ^^^^^^^^^^^^ native Signal mention, notifies Alice
```

Link users with [`tgsb users link`](../reference/cli.md). The Telegram side resolves `@username` mentions only for users it has seen in the group before; mentions of users without a username always work.

## Replies

A reply is forwarded as a native reply to the counterpart of the replied-to message. If that message is unknown, e.g. it is older than the [retention period](../reference/configuration.md#bridge) or was sent before the pair existed, the bridge adds a short italic quote line instead:

```text
Bob:
↪ Does anyone have the address of the restaurant? Ideally with a map
That's at Main Street 5
```

The quote is cut at 80 characters.

On Signal, a reply shows the quoted text that comes with it. For replies from Telegram, the bridge sends along the text of the replied-to message, or a short description such as `[photo]` for media without caption, as one line of at most 300 characters. If the replied-to message came from Signal, the quote shows its original text without the sender name the bridge added on Telegram.

## Media

Photos, videos, GIFs, audio files, voice notes and documents are forwarded natively. Media files only live in a temporary directory during forwarding and are deleted right after delivery. Media from chats which are not part of a pair is never downloaded.

Media which exceeds a size limit is replaced by a placeholder line naming the file:

```text
Alice: Holiday video
[file too large to forward: IMG_4711.mp4 (73.4 MB)]
```

The limits are:

| Limit | Value |
| --- | --- |
| Download from Telegram | 20 MB (Bot API limit) or `max_media_size_mb`, whichever is lower |
| Upload to Telegram | 50 MB (Bot API limit) or `max_media_size_mb`, whichever is lower |
| Download from Signal | `max_attachment_size_mb` (default 25 MB, at most 50 MB) |
| Upload to Signal | `max_attachment_size_mb` (default 25 MB, at most 50 MB) |

If a Telegram group does not allow members to send a kind of media, the bridge sends the text with a line `[media not allowed in this chat: IMG_4711.jpg]` instead.

Albums: a Telegram album arrives on Signal as one message with several attachments. The Telegram side waits [`album_delay`](../reference/configuration.md#telegram) seconds for all parts. Several Signal attachments arrive on Telegram as media groups of up to 10 items. Photos and videos share a group; documents and audio files are grouped by kind.

## Stickers

- Static stickers are forwarded as images, without an emulation note.
- Animated and video Telegram stickers are forwarded as their static thumbnail. Without a thumbnail, the sticker's emoji is sent instead, e.g. `Alice: 😂 (emulated: sticker not supported here)`.
- Signal stickers in formats other than WebP or PNG (e.g. animated ones) become `[sticker] (emulated: sticker not supported here)`.
- Stickers above the size limit also get the emoji fallback instead of a placeholder.

## Reactions

Only reactions consisting of exactly one emoji are bridged. Everything else, e.g. text, several emoji or Telegram custom emoji and paid reactions, is logged (without its content) and skipped.

Each side can show only one reaction of the bridge account per message:

- Telegram → Signal: Signal accepts any emoji. The first member reacting to a message gets a native reaction from the bridge account, and may change it.
- Signal → Telegram: a Telegram bot can set only one reaction per message, and only from Telegram's standard reaction set (which a chat may restrict further). The first fitting reaction becomes the bot's native reaction.

All other reactions to the same message, and reactions the bot cannot set, are sent as a short reply to the message:

```text
Alice reacted with 🦄 (emulated: reaction not supported here)
```

Removing a reaction removes the native reaction, if it belongs to that member, or deletes the emulated reply. Which member holds the native reaction is only known until the next restart; native reactions set before a restart stay in place when removed.

The bot only receives reaction updates if it is a group admin, see [Telegram setup](../getting-started/telegram-setup.md).

## Edits

Edits of text and captions are forwarded in both directions and replace the text of the forwarded message, keeping the sender prefix. Edits of other content, e.g. replaced media or live location updates, are not forwarded.

- An edit cannot add messages: if the edited text exceeds Telegram's length limit, it is cut off and a warning is logged.
- Signal apps only accept edits within a limited time after sending (24 hours at the time of writing).
- Edits of messages older than the retention period cannot be matched and are logged.

## Deletions

Messages deleted on Signal ("delete for everyone") are deleted on Telegram, including all parts of split messages and albums. Telegram only lets bots delete messages younger than 48 hours.

### Deleting a message from Telegram

The Telegram Bot API does not tell bots about deleted messages, so a message deleted the usual way on Telegram stays visible on Signal. To delete a message everywhere, reply to it with the command:

```text
/delete
```

The bot removes the `/delete` command right away, deletes the message's copies on Signal, including all parts of split messages and albums, and then deletes the message on Telegram. For an album, reply to any of its parts: all parts get deleted on both sides. The command is never forwarded, but a forwarded message starting with `/delete` is a normal message.

The message on Telegram goes last on purpose: while Signal is unavailable, the bridge [retries](operations.md#retries-and-the-retry-horizon), and the message stays on Telegram until its copies on Signal are gone. If that does not work within the retry horizon, the message is still there, and you can send `/delete` again later.

- Only the sender of the message, the group owner and admins with the **Delete messages** right may delete a message. The bridge looks up the admins at most once a minute, so changed admin rights apply after up to a minute. Telegram does not tell bots which admin posted anonymously, so anonymous admins may delete any message, even without the **Delete messages** right. A refused command stays in the chat and does nothing, so the sender sees that it did not work.
- Messages which came from Signal cannot be deleted with `/delete`: the bridge can only delete messages on Signal which it posted itself. Telegram admins can still delete them on Telegram the usual way. The same goes for channel posts in a channel's discussion group, which you delete in the channel.
- Replying to a message requires that it still exists, so use `/delete` instead of deleting the message, not after it.
- `/delete@botname` works as well, e.g. in groups with several bots; a command addressed to another bot is forwarded as a normal message.
- The bot deletes the Telegram messages with its **Delete messages** right, which it needs anyway, see [Telegram setup](../getting-started/telegram-setup.md#add-the-bot-to-the-group). Telegram only lets bots delete messages younger than 48 hours; older messages stay on Telegram, and the failure is logged.
- Signal apps only accept deletions within a limited time after sending, like edits, so the copies of older messages may stay visible on Signal.
- A message the bridge does not know, e.g. from before the pair existed or older than the [retention period](../reference/configuration.md#bridge), is only deleted on Telegram.
- The command only works in groups of enabled pairs. With [`deletions`](../reference/configuration.md#pairsforward) switched off for a pair, it deletes nothing but the command itself.

To show the command in Telegram's command menu, send `/setcommands` to @BotFather, choose the bot and send `delete - Reply to a message to delete it on Telegram and Signal`.

## Polls

Polls become text listing the question and the options. Votes and results are not bridged.

```text
Alice: 📊 Poll: Where do we meet?
1. Park
2. Café
(multiple answers)
(emulated: poll not supported here)
```

## Locations

Telegram locations and venues become text with an OpenStreetMap link:

```text
Bob: 📍 Café Central, Main Street 5
https://www.openstreetmap.org/?mlat=48.210033&mlon=16.363449#map=17/48.210033/16.363449
(emulated: location not supported here)
```

Live location updates are not forwarded. Signal has no location message type; Signal apps share locations as map links in normal text, which is forwarded as text.

## Contacts

Shared contacts become vCard-like text with name, phone numbers and email addresses:

```text
Carol: 👤 Dr. Jane Doe
📞 +49 170 0000000
✉️ jane@example.com
(emulated: contact not supported here)
```

Signal can share several contacts in one message; only the first one is forwarded and a warning is logged.

## View-once media

Signal view-once media is not forwarded. The text of the message goes through, followed by a line `[view-once media not forwarded]`.

## Disappearing messages

Signal disappearing message timers are honored on a best effort basis: once the timer of a Signal message expires, the bridge deletes its Telegram copies. It checks once a minute and at startup, so messages which expired while the bridge was down get deleted, too. Pending timers are kept beyond the [retention period](../reference/configuration.md#bridge). The deletion can fail, e.g. if the bot lacks the right to delete messages or Telegram's 48 hour limit for bots applies; such failures are logged, and temporary ones are retried a few times.

Telegram auto-delete timers are not visible to bots, so Telegram messages with a timer stay on Signal.

Keep disappearing messages off in bridged groups, or accept that they disappear on a best effort basis only.
