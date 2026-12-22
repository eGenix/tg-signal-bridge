# Getting started

This page takes you from an empty host to a running bridge for one group pair, in the shortest way. Every step links to a page with the details, the background and what to do if something goes wrong. You don't need those pages for a first setup.

Run all commands in the project directory. The `just tgsb ...` commands run the helper CLI `tgsb` in a one-off container, and the hints they print are ready to copy and paste.

## 1. Check the requirements

You need:

- a Linux host on AMD64 (x86-64) with about 2 GB of free RAM
- Docker with the Docker Compose plugin, [just](https://just.systems/), `flock` (from util-linux), git and `sudo`
- a Telegram account, to create the bot with
- a dedicated phone number for the bridge's Signal account, which can receive an SMS or a voice call. Never use your personal number: registering it for the bridge logs out your Signal app.

Details: [Requirements](installation.md#requirements).

## 2. Install the bridge

```bash
git clone https://github.com/egenix/tg-signal-bridge.git
cd tg-signal-bridge
sudo install -d -o 10001 -g 10001 -m 0700 docker/state/signal-data docker/state/bridge-data docker/state/bridge-config
just docker-pull
just setup
```

This creates the state directories, which hold all data of the bridge, pulls the published container images, creates `.env` for the secrets and writes an example config file.

Details: [Installation](installation.md).

## 3. Create the Telegram bot

1. In Telegram, open a chat with [@BotFather](https://t.me/BotFather) and send `/newbot`. Choose a display name, e.g. `Family Bridge`, and a username ending in `bot`.
2. Send `/setprivacy` to @BotFather, choose your bot and choose **Disable**, so the bot sees all messages in the groups.
3. Put the token from BotFather into `.env`:

    ```bash title=".env"
    TELEGRAM_BOT_TOKEN=7012345678:AAHexampleexampleexampleexample12345
    ```

Details: [Telegram setup](telegram-setup.md).

## 4. Register the Signal account

Replace `+4915112345678` with your dedicated number in international format.

```bash
just tgsb config set-account +4915112345678
just signal-start
just tgsb signal register +4915112345678
```

`just signal-start` starts the `signal-cli` service, which the registration talks to. Signal usually asks for a captcha first: `register` then prints the steps, which come down to solving the captcha in a browser and running `register` again with `--captcha`. Once Signal has sent you the code by SMS:

```bash
just tgsb signal verify +4915112345678 CODE
just tgsb signal set-pin
just tgsb signal set-profile --name "Family Bridge"
```

`verify` needs no PIN for a new number. `set-pin` then sets the PIN which protects the account against being registered by someone else; store it in your password manager. The profile name is what the Signal group members see as the sender of forwarded messages.

Details: [Signal setup](signal-setup.md), including registration by voice call and numbers with an existing PIN.

## 5. Add the bot to the Telegram group

1. Add the bot to the Telegram group as a member.
2. Make it an admin with at least the **Delete messages** right.
3. Send a message in the group, then look up the group's chat ID:

    ```bash
    just tgsb telegram chats
    ```

Note the chat ID of the group, e.g. `-1001234567890`.

Details: [Add the bot to the group](telegram-setup.md#add-the-bot-to-the-group), [Find the chat ID](telegram-setup.md#find-the-chat-id).

## 6. Start the bridge and add the Signal account to the Signal group

Tell the group members about the bridge first, see the [privacy notice](../index.md#privacy-notice).

`signal-cli` only receives group invitations while the bridge is running, so start it now:

```bash
just run
```

In the Signal app, save the bridge's number as a contact and add it to the Signal group. Then look up the group ID:

```bash
just tgsb signal groups
```

Note the group ID, e.g. `QUJDREVGR0hJSktMTU5PUFFSU1RVVldYWVowMTIzNDU=`. If the group is missing, wait a moment and run the command again.

Details: [Add the account to the Signal group](signal-setup.md#add-the-account-to-the-signal-group).

## 7. Connect the two groups

```bash
just tgsb pairs add family --telegram-chat-id -1001234567890 --signal-group-id QUJDREVGR0hJSktMTU5PUFFSU1RVVldYWVowMTIzNDU= --check
just tgsb pairs remove example
just restart
```

This adds the group pair `family`, removes the placeholder pair of the example config and restarts the bridge, which picks up new pairs at startup.

Details: [Configuration](configuration.md).

## 8. Check the result

```bash
just tgsb telegram check
just tgsb status
```

Both commands should report no problems. Send a message in either group: it shows up in the other one within seconds.

## Next steps

- [Tutorial](../tutorial.md): a complete example with two group pairs and what forwarded messages look like
- [Bridging several groups](../guide/pairs.md): add more group pairs to the same bridge
- [Upgrades, backups and rollback](../guide/operations.md): keep `signal-cli` up to date (monthly) and back up the state
- [Moving to a new server](../guide/moving.md)
- [Helper CLI](../guide/cli.md): link users, manage pairs, clean up
