# Known limitations

## Telegram deletions need the `/delete` command

The Telegram Bot API does not report deleted messages to bots, so a message deleted the usual way on Telegram stays visible on Signal. To delete a message on both sides, reply to it with `/delete`, see [Deleting a message from Telegram](content-mapping.md#deleting-a-message-from-telegram). Deletions on Signal are forwarded to Telegram.

A possible later extension is a listen-only Telegram user account, connected via an MTProto client such as [Telethon](https://docs.telethon.dev/), which does receive deletion events. This needs a second Telegram account, an `api_id` / `api_hash` pair and a session file, which has to be protected like a password.

## Messages from other bots are not forwarded

Telegram does not deliver messages from other bots to a bot, so these never reach the bridge.

## Messages can get lost in a crash

The bridge stores no message content, not even temporarily in the database. The price is a small loss window if the bridge crashes, e.g. on a power failure or `SIGKILL`:

- Telegram: the bridge confirms updates to Telegram only after forwarding them. Telegram resends unconfirmed updates after a restart, so nothing gets lost.
- Signal: `signal-cli` removes messages from the Signal server as soon as it receives them. Messages received but not yet forwarded at the time of the crash are lost.

Delivery is at-least-once in a narrow window: a crash right after a message was sent, but before the bridge recorded it, leads to that message being forwarded twice after the restart. A duplicate is preferred over a loss.

Received Signal attachments wait in RAM in the `signal-cli` container until the bridge fetches them, which it does right away. Attachments left there for more than 15 minutes (20 minutes at worst) are deleted, e.g. when the bridge was down at the time.

A graceful shutdown, e.g. `docker compose stop`, first stops receiving, so new Signal messages stay on the Signal server, and then gives queued messages a few seconds to be forwarded. Telegram messages still queued after that are left unconfirmed and forwarded after the restart. Signal messages still queued after that, e.g. because Telegram is unreachable, are lost.

## Retries give up after the retry horizon

While one side is down, the bridge retries with backoff for up to [`retry_horizon_minutes`](../reference/configuration.md#bridge) (default 60). After that, the message is logged as failed and skipped. See [Retries and the retry horizon](operations.md#retries-and-the-retry-horizon).

## Platform time windows and limits

- Signal apps only show edits made within a limited time after sending (24 hours at the time of writing).
- Telegram bots can only delete messages younger than 48 hours, so late Signal deletions and `/delete` commands for older messages fail on Telegram and are logged.
- Edits cannot add messages: an edited text above Telegram's length limit is cut off.
- Media above the size limits becomes a placeholder message, see [Content mapping](content-mapping.md#media).
- Replies, edits, deletions and reactions referring to messages older than the [retention period](../reference/configuration.md#bridge) (default 30 days) cannot be bridged and are logged.

## Reactions

- The bridge account can show only one reaction per message on each side. The first member's reaction is native, reactions of further members become short replies. On Telegram, reactions outside the standard reaction set always become replies.
- Which member holds the native reaction is kept in memory only, so after a restart, removing an earlier native reaction has no effect.
- Telegram custom emoji and paid reactions are ignored.
- Reactions consisting of anything other than a single emoji are skipped.
- The bot receives Telegram reactions only as a group admin.

## Mentions

Telegram and Signal users cannot mention each other directly. Mentions become plain `@Name` text unless the users are linked with `tgsb users link`. The Telegram side resolves `@username` mentions only for users it has already seen in a chat.

## Single contact per message

Signal can share several contacts in one message. Only the first one is forwarded.

## Other content which is not bridged

- poll votes and results
- live location updates
- replaced media in edited messages
- Signal direct messages to the bridge account
- Signal stories, calls and payments

## Config changes partly need a restart

The running bridge applies removed and disabled pairs by itself. New or enabled pairs, changed content switches and global options only apply after a restart. See [Config changes](operations.md#config-changes).

## Supergroup upgrades break old references

When a Telegram basic group is upgraded to a supergroup, its message IDs start anew. The bridge follows the new chat ID automatically, but replies, edits, deletions and reactions referring to messages from before the upgrade are not bridged; replies get the quote fallback instead.

## Disappearing and view-once messages

- Signal disappearing messages are deleted on Telegram on a best effort basis, checked every minute and at startup. The deletion fails if the bot lacks the right to delete messages or Telegram's 48 hour limit for bots applies.
- Telegram auto-delete timers are not visible to bots, so these messages stay on Signal.
- Signal view-once media is not forwarded; only the text goes through.

See [Content mapping](content-mapping.md#disappearing-messages).

## Telegram forum topics

Topics are not mapped. Messages from all topics of a Telegram forum group are forwarded to the one Signal group, and messages from Signal arrive in the forum's General topic.

## Albums split across updates

The Telegram side waits [`album_delay`](../reference/configuration.md#telegram) seconds for the parts of an album. Parts arriving later, or in a later batch of updates, are forwarded as a separate message.
