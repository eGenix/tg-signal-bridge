# Contributing

Thanks for your interest in improving tg-signal-bridge! Bug reports, feature ideas, documentation fixes and code changes are all welcome.

## Reporting issues

- Use the [issue tracker](https://github.com/egenix/tg-signal-bridge/issues) for bugs and feature requests.
- Remove bot tokens, phone numbers, group IDs and message content from logs before posting.
- Report security problems privately, see [SECURITY.md](SECURITY.md).

## Development setup

You need [uv](https://docs.astral.sh/uv/) and git. Docker is only needed to build and run the container images.

```bash
git clone https://github.com/egenix/tg-signal-bridge.git
cd tg-signal-bridge
uv sync                 # creates .venv with Python 3.14 and the dev tools
uvx prek install        # installs the pre-commit hooks
```

## Running checks

```bash
uv run pytest                    # tests with coverage
uv run ruff check src tests      # lint
uv run ruff format src tests     # format
uvx prek run -a                  # all pre-commit hooks
```

The tests do not need Telegram or Signal accounts. The Telegram side runs against a mocked Bot API and the Signal side against a fake `signal-cli` JSON-RPC server.

## Building the docs

```bash
uv sync --group docs
uv run python tools/fetch_docs_assets.py   # local copy of Mermaid
uv run zensical serve                      # preview on http://localhost:8000
uv run zensical build                      # static site in site/
```

## Pull requests

- Create a branch from `main` and keep each pull request focused on one topic.
- Add tests for new features and bug fixes.
- Update the docs if behavior or configuration changes.
- Add an entry to the "Unreleased" section of [CHANGELOG.md](CHANGELOG.md).
- Keep commit messages short: a terse title line, optionally followed by a blank line and short bullet points.
- Never commit secrets, `.env` files, `signal-cli` data or database files.

## Releases

Maintainers create releases as follows:

1. Bump the version in `pyproject.toml` and `src/tg_signal_bridge/__init__.py`.
2. Move the "Unreleased" changelog entries into a new version section with the release date.
3. Commit, then tag with `vX.Y.Z` and push the tag.

The release workflow checks that the tag matches the project version, builds the Python distributions and the container images, and creates a GitHub release with the changelog section as release notes.

## License

By contributing, you agree that your contributions are licensed under the [Apache License 2.0](LICENSE.md).
