# Moving to a new server

To move the bridge to a new server, you copy its state, i.e. the three state directories under `docker/state/` and `.env`, and start it there. The Signal account, the bot, the group pairs and the message map all move along, so nothing needs to be registered or configured again.

!!! danger "Never run both instances at the same time"

    The Signal account must only run in one place. If both servers run `signal-cli` with the same data, the encryption sessions get out of sync, and messages can no longer be decrypted. Telegram also hands each update to only one of them. Stop the old instance before you copy its state, and never start it again afterwards.

## Plan the downtime

The bridge is down from step 2 until step 5. Messages sent in the meantime are not lost:

- Telegram keeps the bot's updates for 24 hours, so finish the move within that time.
- Signal keeps the messages for the account on its servers until `signal-cli` fetches them.

Both sides forward the waiting messages once the bridge runs again.

## 1. Prepare the new server

Install the [requirements](../getting-started/installation.md#requirements) and check out the same version of the project as on the old server. On the old server, in the project directory, these commands show the version of the checkout, the bridge and `signal-cli`:

```bash
git describe --tags --dirty
just tgsb version
just status
```

Then, on the new server:

```bash
git clone https://github.com/egenix/tg-signal-bridge.git
cd tg-signal-bridge
git checkout vX.Y.Z    # the version of the old server
just docker-pull
```

Use the same `signal-cli` version as well: `signal-cli` may migrate its data to a newer format, which an older version cannot read. If you upgraded `signal-cli` on the old server with `just signal-upgrade`, its checkout has a changed `docker/signal-cli/signal-cli.version` (`git describe` then ends in `-dirty`); step 3 copies that file, too. With [local builds](../getting-started/installation.md#building-the-images-locally), skip `just docker-pull` and run `just docker-build` after step 3 instead: the copied `.env` switches the local builds on.

## 2. Stop the old instance and pack its state

On the old server, in the project directory:

```bash
just down
(umask 077 && sudo tar --numeric-owner -C docker/state -czf - signal-data bridge-data bridge-config > ~/tgsb-state.tar.gz)
```

The archive keeps the owner and the permissions of the files and is only readable by you. It goes into your home directory, outside the checkout, so that git never picks it up.

!!! danger "The archive and `.env` are secrets"

    The archive contains the Signal identity keys of the bridge account, and `.env` the bot token. Copy them only over an encrypted connection and delete them once the move is done.

## 3. Copy the state to the new server

From the project directory on the old server:

```bash
scp -p ~/tgsb-state.tar.gz newserver:
scp -p .env newserver:tg-signal-bridge/
```

Replace `newserver` with the new server and `tg-signal-bridge/` with the project directory there. If you upgraded `signal-cli` with `just signal-upgrade` on the old server, also copy the pinned version:

```bash
scp -p docker/signal-cli/signal-cli.version newserver:tg-signal-bridge/docker/signal-cli/
```

## 4. Unpack the state on the new server

On the new server, in the project directory:

```bash
mkdir -p docker/state
sudo tar --numeric-owner -xpzf ~/tgsb-state.tar.gz -C docker/state
chmod 600 .env
just check-state-dirs
```

`just check-state-dirs` checks that the three directories exist and belong to UID `10001`.

## 5. Start the bridge on the new server

```bash
just run
just status
just tgsb telegram check
```

Send a message in one of the groups to check that it gets forwarded. The new server needs no incoming connections and no changes at Telegram or Signal: both sides only see that the bridge connects from a new address.

## 6. Clean up

On the new server, delete the archive:

```bash
rm ~/tgsb-state.tar.gz
```

Once the bridge works on the new server, clean up the old server, so that the old instance cannot be started again by accident and no secrets stay behind. In the project directory there:

```bash
rm ~/tgsb-state.tar.gz .env
sudo rm -rf docker/state backups
```

`backups` holds the backups, which contain the identity keys as well; if you set [`TGSB_BACKUP_DIR`](operations.md#script-environment), delete that directory instead, or keep it somewhere safe. Also remove the cron jobs or Ansible tasks for the old server, e.g. the [monthly `signal-cli` upgrade](operations.md#monthly-cron-job), and set them up on the new server.
