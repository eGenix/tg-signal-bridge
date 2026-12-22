# Upgrades, backups and rollback

This page covers running the bridge: `signal-cli` upgrades, backups, rollback, health checks, config changes, logs and retries. All commands run in the project directory next to `docker-compose.yml`.

## Why `signal-cli` needs regular upgrades

Signal changes its server API often, and `signal-cli` releases older than about three months can stop working. Upgrade monthly. The bridge itself never upgrades anything; trigger upgrades externally, e.g. from cron or Ansible.

The pinned `signal-cli` version, the checksum of its release tarball and the fingerprint of the release signing key live in one place, `docker/signal-cli/signal-cli.version`:

```text
SIGNAL_CLI_VERSION=0.14.10
SIGNAL_CLI_SHA256=706a57d9faae7525cf732936efdabf210146e3c83f9e8ae7e4e62f5946121c33
SIGNAL_CLI_SIGNING_KEY=FA10826A74907F9EC6BBB7FC2BA2CD21B5B09570
```

The public signing key is in `docker/signal-cli/signal-cli-release-key.asc`.

## Upgrading `signal-cli`

How you upgrade depends on where your images come from (see [Get the images](../getting-started/installation.md#get-the-images)):

- **Published images** (the default): the monthly update workflow pins each new `signal-cli` release in the repository, and the images workflow publishes the matching image. Deploy it by updating your checkout and pulling the image:

    ```bash
    git pull
    just docker-pull
    just run
    ```

    Wait until the images workflow for the merged commit has finished (Actions → Docker images), otherwise the new tag does not exist yet and the pull fails.

    This path has no automatic backup or rollback. Take a backup first with `just backup`. To roll back, check out the previous `docker-compose.yml` and run `just run` again; if the new version damaged the data, restore the backup with `just signal-rollback --with-data <backup>` (see [Rollback](#rollback)).

- **Local builds**: the upgrade script below builds the new image, backs up the data and rolls back automatically if `signal-cli` does not come up healthy. It needs [local builds](../getting-started/installation.md#building-the-images-locally) switched on and refuses to run otherwise, because `docker compose` would keep running the published image. The same goes for image rollbacks; restoring data works in both modes.

### The upgrade script

There are two ways to upgrade with the script, depending on how your deployment follows releases:

| Command | Use when |
| --- | --- |
| `just signal-upgrade` | The deployment tracks upstream directly: upgrade to the latest `signal-cli` release (or `just signal-upgrade 0.14.11` for a specific one) and pin it locally. |
| `just signal-upgrade --pinned` | The deployment follows this repository: deploy exactly the version pinned in the repo, e.g. after merging the pull request of the monthly update workflow and pulling. |

Both run `scripts/signal-cli-upgrade.sh upgrade`, which works from any directory and needs `docker`, `tar`, `flock` and, except with `--pinned`, `curl`, `sha256sum`, `gpg`, `awk` and `jq` or `python3`. The upgrade:

1. determines the target version and exits with "nothing to do" if it is already deployed, or if the latest release is older than the deployed version
2. downloads the release tarball, checks its SHA-256 against the digest GitHub publishes and its release signature against the pinned signing key (not for `--pinned`: the repo pin was checked the same way by the update workflow)
3. tags the running image as `tg-signal-bridge/signal-cli:previous`, pins the new version and builds the new image, which verifies the checksum again
4. stops the stack and backs up the state directories into `backups/<timestamp>/`
5. starts the services which were running before and waits up to 5 minutes for the Signal side to become healthy
6. on success, deletes old backups, keeping the last 10 (`--keep N` changes this)
7. if the health check fails, an error occurs or the run gets interrupted, rolls back to the previous image automatically (image only, the data stays as it is)

`--force` rebuilds a version which is already deployed, or allows a downgrade to an explicit older version.

Only the Signal side decides about a rollback: `signal-cli` must report healthy and, if the bridge runs, `tgsb health --quick --only signal --started-after <restart time>` must succeed in the bridge container. Telegram outages and degraded pairs never trigger a rollback. A stack which was stopped before the upgrade stays stopped, and its health is not checked.

Image tags:

| Tag | Image |
| --- | --- |
| `tg-signal-bridge/signal-cli:current` | the pinned version, which `docker compose` runs |
| `tg-signal-bridge/signal-cli:<version>` | each version built by the script |
| `tg-signal-bridge/signal-cli:previous` | the rollback target |

!!! warning "Image pruning removes the rollback target"

    `docker image prune -a` and `docker system prune -a` delete unused tagged images, including `:previous`. An image rollback is impossible afterwards; the data backups are not affected. Exclude the images from pruning, e.g. with `--filter "label!=tg-signal-bridge.signal-cli.version"`, or prune only right before an upgrade.

All output goes to stderr with UTC timestamps:

```text
2026-12-01T04:00:02Z [signal-cli-upgrade] latest signal-cli release: 0.14.11
2026-12-01T04:00:02Z [signal-cli-upgrade] upgrading signal-cli 0.14.10 -> 0.14.11
...
2026-12-01T04:02:41Z [signal-cli-upgrade] upgrade to signal-cli 0.14.11 succeeded (backup: /opt/tg-signal-bridge/backups/20261201T040112Z)
```

`just signal-upgrade` without `--pinned` changes `docker/signal-cli/signal-cli.version` in your checkout. Commit the change, or reset it before pulling project updates which bump the version themselves.

### The deploy lock

The upgrade script holds the lock file `.deploy.lock` in the project directory while it runs. The recipes which build or (re)start the stack (`just setup`, `just run`, `just restart`, `just down`, `just docker-pull`, `just docker-build`) take the same lock and wait up to 15 minutes for a running upgrade to finish. A second upgrade run exits with code 1 right away.

### Monthly cron job

The cron job and the Ansible task below use the upgrade script, so they need [local builds](../getting-started/installation.md#building-the-images-locally). With the published images, run `git pull && just docker-pull && just run` instead, after the merged update has been published (see below).

```cron
# m h dom mon dow  command
0 4 1 * *  /opt/tg-signal-bridge/scripts/signal-cli-upgrade.sh upgrade >>/var/log/tgsb-upgrade.log 2>&1 || echo "signal-cli upgrade failed with exit code $?, see /var/log/tgsb-upgrade.log"
```

Cron mails the `echo` output to the job owner, so you only hear about failures. Use `upgrade --pinned` if the host follows the repository instead.

### Ansible

```yaml
- name: Upgrade signal-cli for tg-signal-bridge
  ansible.builtin.command:
    cmd: /opt/tg-signal-bridge/scripts/signal-cli-upgrade.sh upgrade --pinned
  register: signal_cli_upgrade
  changed_when: "'upgrade to signal-cli' in signal_cli_upgrade.stderr"
  failed_when: signal_cli_upgrade.rc != 0

- name: Show the upgrade log
  ansible.builtin.debug:
    var: signal_cli_upgrade.stderr_lines
  when: signal_cli_upgrade is changed or signal_cli_upgrade is failed
```

### Script exit codes

| Code | Meaning |
| --- | --- |
| 0 | Success, or nothing to do |
| 1 | General error, e.g. missing tool, another run in progress, docker error |
| 2 | Usage error, also an invalid `--keep` or `TGSB_HEALTH_TIMEOUT` |
| 3 | Upgrade failed (health check, error or interrupt), automatic rollback to the previous image succeeded |
| 4 | Rollback failed (automatic or manual), manual intervention needed |
| 5 | Download, checksum or signature verification failed, nothing changed |
| 6 | Image build failed, nothing changed |
| 7 | Backup failed, upgrade aborted, previous version restarted |
| 8 | `status`: a running service is not healthy |

On exit code 4, the script logs a hint. Check `just status` and the log; if the new version damaged the data, restore it with `just signal-rollback --with-data <backup dir>`, using the backup directory from the log.

### Script environment

| Variable | Default | Description |
| --- | --- | --- |
| `COMPOSE_PROJECT_NAME` | `tg-signal-bridge` | Compose project name |
| `TGSB_BACKUP_DIR` | `<project>/backups` | Backup root directory |
| `TGSB_BACKUP_KEEP` | `10` | Backups kept after an upgrade and by `prune-backups` |
| `TGSB_HEALTH_TIMEOUT` | `300` | Seconds to wait for healthy services |
| `GITHUB_TOKEN` | (none) | Optional, avoids GitHub API rate limits; passed to curl via a private header file, not on the command line |

## Upgrading the bridge

With the published images:

```bash
git pull
just docker-pull
just run
```

`docker-compose.yml` pins the bridge image to the version of your checkout, so updating the checkout selects the new image. With local builds, rebuild instead of pulling:

```bash
git pull
just docker-build
just run
```

Check the [changelog](../changelog.md) before upgrading. The bridge migrates its database schema automatically.

## Backups

```bash
just backup              # keep all backups
just backup --keep 10    # then delete all but the last 10
```

This stops the running services, writes the state directories `docker/state/signal-data`, `bridge-data` and `bridge-config` into `backups/<timestamp>/` and starts the services again. Every archive is checked after writing. Every upgrade creates a backup, too.

```text
backups/20261201T040112Z/
    signal-data.tar.gz      signal-cli data dir (Signal identity keys)
    bridge-data.tar.gz      database
    bridge-config.tar.gz    bridge.toml
    signal-cli.version      signal-cli version the data belongs to
```

Not backed up: `signal-cli`'s `attachments`, `avatars` and `stickers` directories and the bridge's temporary media directory `/data/media`. These hold caches and decrypted media. If you change [`media_dir`](../reference/configuration.md#bridge), keep it under `/data/media` or outside `/data`, otherwise it ends up in the backups.

!!! danger "Backups are secrets"

    They contain the Signal identity keys of the bridge account. The script writes them with mode `0600` into `0700` directories. Store off-site copies encrypted.

Successful upgrades delete old backups, keeping the last 10. To prune manually:

```bash
just prune-backups --keep 5
```

Pruning only touches directories named `<timestamp>` or `<timestamp>-pre-rollback` directly in the backup directory, oldest first.

## Rollback

```bash
just signal-rollback                                      # image only
just signal-rollback --with-data backups/20261201T040112Z  # image and data
```

The default rollback restores the previous image (`tg-signal-bridge/signal-cli:previous`), pins its version again and restarts the stack. The data stays as it is.

Restoring the data as well is an explicit choice, for a reason: after the new version has processed messages, restoring old Signal session state can break the sessions with other members' devices. Only restore data if the new version damaged it, e.g. if it migrated the data dir in a way the old version cannot read. `--with-data` restores all three state directories, including the config. Before restoring, the script backs up the current data into `backups/<timestamp>-pre-rollback/`.

The automatic rollback after a failed upgrade always restores the image only. The data backup taken before the upgrade is kept, and its path is logged.

With the published images, there are no local previous images, so `just signal-rollback` without `--with-data` refuses to run. `just signal-rollback --with-data <backup>` restores only the data, the same way and with the same safety backup, and keeps the configured image. To go back to an older image, check out the previous `docker-compose.yml` first.

## Config changes

The bridge checks its config file every 30 seconds:

- removed and disabled pairs stop right away, also for messages already queued
- all other changes, e.g. new pairs, enabled pairs, changed content switches or global options, need a restart; the bridge logs `Config changed: restart to apply additions/changes`
- an invalid or unreadable file is logged once and the current config stays in effect, so a half-edited file never stops pairs

```bash
just restart
```

The helper CLI prints after each change whether it applies by itself or needs a restart.

## Health checks

Both services have Docker health checks:

| Service | Check |
| --- | --- |
| `signal-cli` | Sends JSON-RPC `version` and `listAccounts` requests to the daemon. |
| `bridge` | `tgsb health --quick`: the bridge writes a status file every 30 seconds; the check fails if the file is older than 120 seconds, the bridge is not running or a side was recorded as unhealthy. |

The full check `tgsb health` additionally connects to both platforms:

```bash
just tgsb health
```

Each side reports a short problem message when it is unhealthy:

| Side | Message | Meaning |
| --- | --- | --- |
| Telegram | `another instance is polling` | Another program uses the same bot token, e.g. a second bridge or `tgsb telegram chats --force` |
| Telegram | `polling crashed: ...` | The update loop failed; it restarts by itself |
| Telegram | `processing updates failing`, `album processing failing` | Updates keep failing; after 5 attempts an update is skipped and logged |
| Telegram | `media downloads failing` | Downloads keep failing; after 5 attempts the file becomes a placeholder |
| Signal | `signal-cli unavailable: ...` | The daemon is not reachable |
| Signal | `account +********78 not registered in signal-cli ...` | The account is missing, see [Signal setup](../getting-started/signal-setup.md) |
| Signal | `not subscribed to Signal messages` | The bridge receives no Signal messages; it keeps retrying |
| Signal | `handling Signal messages failed N times in a row` | Incoming messages keep failing |

The problems clear once the side works again.

### Degraded pairs

A pair is *degraded* when its target chat is unavailable, e.g. the bot was removed from the Telegram group, the Signal account left the Signal group or lost its posting rights, or a chat no longer exists. The bridge then:

- marks the whole pair as degraded right away, instead of retrying
- logs and skips the messages of that pair, so the other pairs keep working
- checks the chat again every 10 minutes and resumes the pair automatically once it is reachable

Problems with a single message, e.g. a group which does not allow a kind of media, do not degrade a pair; the bridge logs them and goes on.

A pair also gets degraded with the reason `internal error` after 5 unexpected errors in a row, which point to a bug. Such a pair only resumes after a restart; please [report the problem](https://github.com/egenix/tg-signal-bridge/issues) with the log.

Degraded is not unhealthy: a per chat problem neither marks the container unhealthy nor triggers an upgrade rollback. `tgsb health --quick` reports degraded pairs as warnings and still succeeds, the full `tgsb health` exits with code 6, and `tgsb status` shows the reason:

```text
pair neighbors degraded (telegram->signal) since 2026-12-03T18:22:05+00:00: chat unavailable: not a member of the group
```

See the [CLI reference](../reference/cli.md#exit-codes) for all exit codes.

## Signal rate limit challenges

Signal sometimes asks an account to prove it is not a spammer before it may send more messages. `signal-cli` then reports a `PROOF_REQUIRED` failure with a challenge token, which the bridge logs together with a hint. Affected messages are retried with a backoff of at least 5 minutes until the challenge is solved or the retry horizon passes.

To solve the challenge:

1. Find the challenge token in the logs: `just logs | grep -i -e proof -e challenge`.
2. Open [signalcaptchas.org/challenge/generate.html](https://signalcaptchas.org/challenge/generate.html), solve the captcha and copy the link address of **Open Signal** (`signalcaptcha://...`).
3. Submit both; the command prompts for missing values:

    ```bash
    just tgsb signal challenge
    ```

    ```text
    Challenge accepted; sending should work again.
    ```

## Logs

```bash
just logs            # all services
just logs bridge     # bridge only
```

The log level comes from `TGSB_LOG_LEVEL` in `.env`:

| Level | Content |
| --- | --- |
| `ERROR` | Failed forwards, unhealthy sides, degraded pairs |
| `WARNING` | Retries, ignored chats, sides back to healthy, resumed pairs |
| `INFO` | Startup, skipped content, purges, config changes (default) |
| `DEBUG` | Every forwarded event, duplicates, filtered content |
| `TRACE` | Complete events and protocol details |

Bot tokens are always removed from the logs, and phone numbers are masked except for their last two digits, e.g. `+********78`.

!!! note "Privacy of debug logs"

    `DEBUG` and `TRACE` output can contain message content. Use them for troubleshooting only.

Docker keeps up to five log files of 10 MB per container.

## Retention and cleanup

The bridge purges message map entries older than [`retention_days`](../reference/configuration.md#bridge) once a day. Replies, edits, deletions and reactions referring to purged messages can no longer be bridged. Entries with a pending disappearing message timer are kept until the timer has run. To purge manually, e.g. after lowering the retention:

```bash
just tgsb db cleanup
```

## Shutdown and restarts

On `docker compose stop` or `just restart`, the bridge first stops receiving from both sides, then gives queued messages up to 5 seconds to be forwarded:

- Signal messages not yet received stay on the Signal server and arrive after the restart.
- Telegram updates are only confirmed once forwarded, so queued Telegram messages are delivered again after the restart.
- Signal messages which were received but are still queued when the time is up are lost.

See [Known limitations](known-limitations.md#messages-can-get-lost-in-a-crash) for crashes.

## Retries and the retry horizon

When forwarding fails temporarily, e.g. because one side is down or rate limits apply, the bridge retries with exponential backoff and some jitter, starting at 1 second and doubling up to 5 minutes, honoring waiting times the platforms ask for. Messages within a pair stay in order: later messages wait for the failing one.

[`retry_horizon_minutes`](../reference/configuration.md#bridge) (default 60) after the bridge received a message, it gives up on it, logs it as failed and goes on with the next one. Once a message hit the horizon, the queued messages behind it which are older than the horizon fail right away, so that a backlog for a target which is down clears within about one horizon. A message which the receiving side rejects permanently is logged and skipped at once.

There is a trade-off on the Telegram side: the bridge confirms a batch of Telegram updates only after all its messages are forwarded, so that nothing gets lost in a crash. While one pair waits for a retry of a Telegram message, Telegram intake for *all* pairs waits as well. Telegram keeps unconfirmed updates for about 24 hours, so the horizon is limited to 12 hours. Keep it short: a longer horizon rides out longer outages of one side, but delays every pair for that long.
