# API reference

The API reference is generated from the docstrings in the source code. It is meant for contributors; running the bridge needs none of it.

| Module | Purpose |
| --- | --- |
| [`model`](model.md) | Platform neutral events, outgoing messages, errors and the `Side` interface |
| [`config`](config.md) | TOML config models, loading, validation and the comment preserving editor |
| [`store`](store.md) | SQLite store: message map, user map, processed events |
| [`bridge`](bridge.md) | Core router: per pair queues, retries, degraded pairs, chat migration, purge |
| [`emulation`](emulation.md) | Content filtering, sender prefix and emulation of polls, locations, contacts, stickers and reactions |
| [`formatting`](formatting.md) | UTF-16 offset helpers, name sanitizing and style downgrades |
| [`telegram_side`](telegram_side.md) | Telegram side based on python-telegram-bot |
| [`signal_side`](signal_side.md) | Signal side talking to the `signal-cli` daemon |
| [`signal_rpc`](signal_rpc.md) | Async JSON-RPC client for `signal-cli` |
| [`health`](health.md) | Status file and health evaluation |
| [`logs`](logs.md) | Logging setup with token redaction |
| [`cli`](cli.md) | The `tgsb` helper CLI |

::: tg_signal_bridge
    options:
      show_root_heading: false
      members: false
