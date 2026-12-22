# Bridging several groups

One bridge instance can connect any number of Telegram groups with Signal groups. Each connection is a *group pair*: one Telegram group and one Signal group whose messages are forwarded to each other. All pairs share the same Telegram bot, the same Signal account and the same database, so you set up the bot and the account only once.

## How pairs work

- Each pair connects exactly one Telegram group with exactly one Signal group. A group can only be part of one pair, so you cannot forward one Telegram group into two Signal groups, or merge two groups into one.
- The pairs are independent: messages, replies, reactions and deletions never cross from one pair to another, and the [content switches](../reference/configuration.md#pairsforward), e.g. no reactions, apply per pair.
- The bot appears in every bridged Telegram group under the same name, and the Signal account in every bridged Signal group under the same profile name.
- Each pair keeps the message order in both directions. If one pair cannot deliver, e.g. because the bot was removed from its Telegram group, only that pair gets [degraded](operations.md#degraded-pairs); the others continue.
- The bridge only forwards between configured pairs. Messages in other groups the bot or the account is in are ignored.

## Add another pair

The bridge is stopped briefly in step 3 and picks up the new pair when it starts again.

1. Add the bot to the new Telegram group and make it an admin with the **Delete messages** right, as for the first group (see [Telegram setup](../getting-started/telegram-setup.md#add-the-bot-to-the-group)).
2. Add the bridge's Signal account to the new Signal group (see [Signal setup](../getting-started/signal-setup.md#add-the-account-to-the-signal-group)). Tell the members of both groups about the bridge first, see the [privacy notice](../index.md#privacy-notice).
3. Find the Telegram chat ID. `telegram chats` only lists chats with updates the bridge has not fetched yet, so stop the bridge first:

    ```bash
    just compose stop bridge
    ```

    Then send a harmless message in the new Telegram group, e.g. "hello", and run:

    ```bash
    just tgsb telegram chats
    ```

    The message is forwarded to the new Signal group once the pair exists. Messages sent in the other groups in the meantime are not lost either; the bridge forwards them once it runs again.

4. Find the Signal group ID:

    ```bash
    just tgsb signal groups
    ```

5. Add the pair under a name of your choice and start the bridge again:

    ```bash
    just tgsb pairs add neighbors --telegram-chat-id -1009876543210 --signal-group-id WllYV1ZVVFNSUVBPTk1MS0pJSEdGRURDQkEwMTIzNDU= --check
    just run
    ```

    Add `--disable TYPE` to switch off content types for the new pair right away, e.g. `--disable reactions`.

6. Check the pairs:

    ```bash
    just tgsb telegram check
    just tgsb status
    ```

The [Tutorial](../tutorial.md#4-add-a-second-pair-without-reactions) walks through the same steps with example output.

## Manage the pairs

| Task | Command | Takes effect |
| --- | --- | --- |
| List all pairs with their IDs | `just tgsb pairs list` | — |
| Switch content types on or off | `just tgsb pairs set NAME --disable reactions` | after `just restart` |
| Pause a pair | `just tgsb pairs disable NAME` | within about 30 seconds |
| Resume a paused pair | `just tgsb pairs enable NAME` | after `just restart` |
| Remove a pair | `just tgsb pairs remove NAME` | within about 30 seconds |
| Show the state of each pair | `just tgsb status` | — |

Pausing and removing take effect without a restart, so stopping a bridge never has to wait. Removing a pair does not remove the bot or the Signal account from the groups; do that in the apps if the bridge should leave them.

See [`tgsb pairs`](../reference/cli.md#tgsb-pairs) for all options and [`[[pairs]]`](../reference/configuration.md#pairs) for the config file format.

## Things to keep in mind

- All pairs share the rate limits of the one bot and the one Signal account. Signal in particular limits how many messages an account may send; a bridge with many busy groups may run into [rate limit challenges](operations.md#signal-rate-limit-challenges) more often.
- While one pair is waiting for a side which is down, Telegram messages of the other pairs are delayed as well, since the bridge confirms Telegram updates in batches; see [Retries and the retry horizon](operations.md#retries-and-the-retry-horizon).
- The [user links](cli.md) for mentions are global: a linked user is recognized in every pair.
