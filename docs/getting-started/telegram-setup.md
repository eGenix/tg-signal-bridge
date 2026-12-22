# Telegram setup

The bridge posts to Telegram as a bot. You need:

- the bot token, which goes into `TELEGRAM_BOT_TOKEN` in `.env`
- the chat ID of each Telegram group to bridge, which goes into the group pairs

## Create the bot

1. Open a chat with [@BotFather](https://t.me/BotFather) in Telegram.
2. Send `/newbot`.
3. Enter a display name, e.g. `Family Bridge`. Group members see it as the sender of all forwarded messages.
4. Enter a username ending in `bot`, e.g. `family_bridge_bot`.
5. BotFather replies with the token, which looks like `7012345678:AAH...`. Put it into `.env`:

    ```bash title=".env"
    TELEGRAM_BOT_TOKEN=7012345678:AAHexampleexampleexampleexample12345
    ```

!!! warning "The token is a secret"

    Anyone with the token controls the bot. If it leaks, send `/revoke` to @BotFather and put the new token into `.env`.

## Disable privacy mode

By default, bots in groups only see commands and replies to their own messages. The bridge needs to see all messages:

1. Send `/setprivacy` to @BotFather.
2. Choose your bot.
3. Choose **Disable**.

Privacy mode only applies when the bot joins a group. If the bot is already a member, remove it from the group and add it again. Group admins see all messages regardless of privacy mode, so making the bot an admin (next step) also works.

Optionally, send `/setjoingroups` to @BotFather and disable it once the bot is in all your groups, so nobody else can add it to theirs.

## Add the bot to the group

1. Open the Telegram group, then **Add members** and search for the bot's username.
2. Make the bot an admin: open the group info, **Administrators**, **Add admin**, choose the bot.
3. Grant at least **Delete messages**. The bot needs no other rights.

Admin rights are required for two features:

| Right | Needed for |
| --- | --- |
| Admin status | Receiving reaction updates (Telegram only sends them to admins) |
| Delete messages | Deleting messages on request from the Signal side, and the [`/delete` command](../guide/content-mapping.md#deleting-a-message-from-telegram) |

Without admin rights the bridge still forwards messages, but no reactions from Telegram, no deletions from Signal, and `/delete` only deletes the copies on Signal.

## Find the chat ID

Send any message in the group, so the bot receives an update from it. Then, while the bridge is **not** running:

```bash
just tgsb telegram chats
```

```text
            Chats in pending updates
┏━━━━━━━━━━━━━━━━┳━━━━━━━━━━━━┳━━━━━━━━━━━━━━━━━━┓
┃ Chat ID        ┃ Type       ┃ Title            ┃
┡━━━━━━━━━━━━━━━━╇━━━━━━━━━━━━╇━━━━━━━━━━━━━━━━━━┩
│ -1001234567890 │ supergroup │ Family           │
│ 98765432       │ private    │ Jane Doe         │
└────────────────┴────────────┴──────────────────┘
Missing a group? Send a message in it and run this command again.
```

Note the ID of the group, here `-1001234567890`. Supergroup IDs start with `-100`, basic group IDs are shorter negative numbers.

Telegram only lets one client fetch a bot's updates, so the command refuses to run while the bridge runs, and for up to 2 minutes after it stopped unexpectedly. Stop the bridge with `just compose stop bridge` if needed. Telegram keeps updates for 24 hours, and the command reads the first 100; if the group is missing, send another message and try again. The command does not confirm the updates, so the bridge still forwards these messages once the group is part of a pair.

## Basic groups and supergroups

Telegram has two kinds of groups. Basic groups get upgraded to supergroups automatically, e.g. when they grow or an admin changes certain settings, and the upgrade changes the chat ID.

The bridge detects the upgrade, moves the pair to the new ID and updates `telegram_chat_id` in the config file. The bot has to be in the group at that moment. You find the event in the log:

```text
Telegram chat -987654321 migrated to -1001234567890 (pair family); earlier messages can no longer be referenced
```

Message IDs start anew in the supergroup, so the bridge cannot match messages from before the upgrade anymore. Replies to them get the [quote fallback](../guide/content-mapping.md#replies); edits, deletions and reactions referring to them are not bridged.

To avoid this, upgrade a basic group to a supergroup before you bridge it, e.g. by making the group's history visible to new members in the group settings.

## Check the setup

After adding the group pairs, check the bot's rights in all configured chats:

```bash
just tgsb telegram check
```

The command reports the privacy mode and, per pair, whether the bot is admin, may delete messages and sees all messages. It exits with code 1 if something is missing.

Next: [Signal setup](signal-setup.md).
