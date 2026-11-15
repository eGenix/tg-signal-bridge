# Development

## Requirements

- [uv](https://docs.astral.sh/uv/), which also installs Python 3.14
- [just](https://just.systems/) as task runner
- Docker with the compose plugin, only for building and running the images
- optional: `shellcheck` for linting the shell scripts

```bash
git clone https://github.com/egenix/tg-signal-bridge.git
cd tg-signal-bridge
uv sync               # creates .venv with the dev tools
uvx prek install      # installs the pre-commit hooks
just                  # lists all recipes
```

## Project layout

```text
src/tg_signal_bridge/
    model.py           neutral events, outgoing messages, errors, Side interface
    config.py          TOML config models, loading and editing
    store.py           SQLite store (message map, user map, processed events)
    bridge.py          core router: queues, retries, degraded pairs, migration
    emulation.py       sender prefix, content filtering and emulation
    formatting.py      UTF-16 helpers, name sanitizing, style downgrades
    telegram_side.py   Telegram side (python-telegram-bot)
    signal_side.py     Signal side
    signal_rpc.py      JSON-RPC client for signal-cli
    health.py          status file and health checks
    logs.py            logging setup with token redaction
    cli.py             tgsb helper CLI
tests/                 pytest suite
tests/fakes/           fake Bot API, fake signal-cli daemon, fake sides
docker/bridge/         bridge image
docker/signal-cli/     signal-cli image, entrypoint, health check, pinned version and signing key
scripts/               signal-cli upgrade, rollback and backup script
tools/                 docs asset fetcher, changelog section extractor
docs/                  this documentation (Zensical)
docker-compose.yml     deployment
justfile               task recipes
```

The core only deals with the neutral types from `model`. Each side translates its native updates into these events and accepts `OutgoingMessage` objects for sending. Offsets of styles and mentions are always UTF-16 code units, which is what both Telegram and Signal use.

## Tests

```bash
just test                       # full suite, 4 parallel workers, with coverage
just test tests/test_bridge.py  # extra args go to pytest
just lint                       # ruff, plus shellcheck if installed
just format                     # format and apply safe fixes
```

The tests need no Telegram or Signal accounts and no network access. They use these fakes:

| Fake | Replaces |
| --- | --- |
| `tests/fakes/telegram_api.py` | The Telegram Bot API, plugged into python-telegram-bot at the HTTP layer. It answers calls with canned JSON, records them and serves file downloads, so the real library code runs. |
| `tests/fakes/fake_signal_cli.py` | The `signal-cli` daemon: a JSON-RPC server on `127.0.0.1` speaking the same protocol and error codes. Tests push envelopes into it and inject failures. |
| `tests/fakes/fake_side.py` | A complete side in memory, used to test the core router. It records calls and fails on request. |

## Manual tests against real accounts

The fakes cannot catch changes on the platforms' side, so test against real accounts before a release and after `signal-cli` upgrades.

Setup:

1. Create a test bot and a Telegram test group, as in [Telegram setup](getting-started/telegram-setup.md).
2. Register a spare number with Signal and create a Signal test group, as in [Signal setup](getting-started/signal-setup.md).
3. Add a test pair and start the stack with `just run`.
4. Use two personal accounts, one per platform, and keep `just logs bridge` running.

Checklist, in both directions unless noted:

- [ ] text with bold, italic, strikethrough, spoiler, monospace; on Telegram also underline, code block, text link and block quote
- [ ] long text above 4096 characters (split on Telegram)
- [ ] reply to a forwarded message and to a message from before the pair existed (quote fallback)
- [ ] mention of a linked user and of an unlinked user
- [ ] photo with caption, album of several photos, video, voice note, document
- [ ] file above the size limit (placeholder)
- [ ] static sticker and animated sticker
- [ ] reaction from the Telegram standard set, reaction outside it (emulated on Telegram), removal of both
- [ ] edit of a text and of a caption
- [ ] deletion on Signal (deleted on Telegram); deletion on Telegram (stays on Signal)
- [ ] poll, location, venue, contact
- [ ] Signal view-once media (text only) and a disappearing message (deleted on Telegram after the timer)
- [ ] message sent while the bridge is stopped (forwarded after `just run`)
- [ ] bot removed from the Telegram group (pair degraded in `tgsb status`, resumed after adding it back)
- [ ] `tgsb health` and `just status` report healthy

## Documentation

```bash
uv sync --group docs
uv run python tools/fetch_docs_assets.py   # local copy of Mermaid, once
just docs-serve                            # preview on http://localhost:8000
uv run zensical build --strict             # what CI runs
```

The API reference is generated from the docstrings. When adding a module, add a page `docs/reference/api/<module>.md` with `::: tg_signal_bridge.<module>` and a nav entry in `zensical.toml`.

## Releases

1. Bump the version in `pyproject.toml` and `src/tg_signal_bridge/__init__.py`.
2. Move the "Unreleased" entries in `CHANGELOG.md` into a new version section with the release date.
3. Commit, tag with `vX.Y.Z` and push the tag:

    ```bash
    git tag v0.2.0
    git push origin v0.2.0
    ```

The release workflow checks that the tag matches both version strings, runs the tests, builds the Python distributions and the container images and creates a GitHub release with the changelog section as release notes. The images are published to the GitHub container registry as `ghcr.io/egenix/tg-signal-bridge` and `ghcr.io/egenix/tg-signal-bridge-signal-cli`, tagged `X.Y.Z` and `X.Y`.

To publish the Python distribution by hand, e.g. to test the packaging, set `UV_PUBLISH_TOKEN` and run `just publish-test` (TestPyPI) or `just publish` (PyPI). Both build a fresh distribution first.

A monthly workflow checks for new `signal-cli` releases, verifies the digest and the release signature and opens a pull request updating `docker/signal-cli/signal-cli.version`. Deployments which follow the repository deploy the merged pin with `just signal-upgrade --pinned`.
