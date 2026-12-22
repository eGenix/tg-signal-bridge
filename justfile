# tg-signal-bridge task runner (https://just.systems)

set shell := ["bash", "-euo", "pipefail", "-c"]
set positional-arguments

# Project version (single source: pyproject.toml), used for the locally built
# bridge image tag
export BRIDGE_VERSION := `sed -n 's/^version *= *"\([^"]*\)".*/\1/p' pyproject.toml | head -n 1`

# Pinned signal-cli version (single source: docker/signal-cli/signal-cli.version).
# The image build reads the file itself; exporting the values here records
# them as image labels.
export SIGNAL_CLI_VERSION := `sed -n 's/^SIGNAL_CLI_VERSION=//p' docker/signal-cli/signal-cli.version`
export SIGNAL_CLI_SHA256 := `sed -n 's/^SIGNAL_CLI_SHA256=//p' docker/signal-cli/signal-cli.version`

compose := "docker compose"
# Recipes which build or (re)start the stack share this lock with the
# upgrade script, so they never run during an upgrade
locked_compose := "flock -w 900 .deploy.lock docker compose"
upgrade_script := "scripts/signal-cli-upgrade.sh"

# List available recipes
default:
    @just --list

# --- Development ----------------------------------------------------------------

# Remove build and distribution artifacts
clean:
    rm -rf build dist site

# Also remove caches, bytecode and editor backup files
distclean: clean
    rm -rf .pytest_cache .ruff_cache .coverage htmlcov .testmondata
    find . -path ./.venv -prune -o -path ./.git -prune -o -type d -name __pycache__ -print0 | xargs -0 -r rm -rf
    find . -path ./.venv -prune -o -path ./.git -prune -o -type f \( -name '*~' -o -name '*.bak' -o -name '*.orig' -o -name '*.swp' -o -name '.#*' \) -print0 | xargs -0 -r rm -f

# Build sdist and wheel
build:
    uv build

# Create a fresh distribution in dist/
dist: clean build
    ls -l dist

# Upload the distribution to TestPyPI (token: UV_PUBLISH_TOKEN)
publish-test: dist
    uv publish --publish-url https://test.pypi.org/legacy/ --check-url https://test.pypi.org/simple/ dist/*

# Upload the distribution to PyPI (token: UV_PUBLISH_TOKEN)
publish: dist
    uv publish dist/*

# Run the test suite (extra args are passed to pytest)
test *args:
    uv run pytest -n 4 "$@"

# Run linters
lint:
    uv run ruff check .
    uv run ruff format --check .
    if command -v shellcheck >/dev/null; then shellcheck scripts/*.sh docker/signal-cli/healthcheck.sh docker/signal-cli/entrypoint.sh; fi

# Format the code and apply safe lint fixes
format:
    uv run ruff format .
    uv run ruff check --fix .

# Build the documentation
docs: docs-assets
    uv run --group docs zensical build

# Serve the documentation locally with live reload
docs-serve: docs-assets
    uv run --group docs zensical serve

# Fetch the third party JavaScript assets for the docs site
docs-assets:
    uv run --group docs python tools/fetch_docs_assets.py

# --- Deployment -----------------------------------------------------------------

# Bind-mounted state dirs (see docker-compose.yml), owned by the containers' user
state_dirs := "docker/state/signal-data docker/state/bridge-data docker/state/bridge-config"

# First-time setup: check the state dirs, create .env (mode 600) and an example config
setup: check-state-dirs
    if [[ ! -f .env ]]; then install -m 600 .env.example .env; echo "Created .env from .env.example; set TELEGRAM_BOT_TOKEN in it"; else chmod 600 .env; fi
    if {{locked_compose}} run --rm --no-deps --entrypoint test bridge -f /config/bridge.toml; then echo "Config exists in docker/state/bridge-config"; else {{locked_compose}} run --rm --no-deps bridge config init; fi

# Check that the state dirs exist and belong to UID/GID 10001
check-state-dirs:
    #!/usr/bin/env bash
    set -euo pipefail
    bad=0
    for dir in {{state_dirs}}; do
        if [[ ! -d "${dir}" ]] || [[ "$(stat -c '%u:%g' "${dir}")" != "10001:10001" ]]; then
            echo "missing or not owned by 10001:10001: ${dir}" >&2
            bad=1
        fi
    done
    if ((bad)); then
        echo "Create them with:" >&2
        echo "  sudo install -d -o 10001 -g 10001 -m 0700 {{state_dirs}}" >&2
        exit 1
    fi

# Start the stack in the background
run:
    {{locked_compose}} up -d

# Start only signal-cli and wait until it is healthy, e.g. for the Signal registration
signal-start:
    {{locked_compose}} up -d --wait signal-cli

# Restart the bridge, e.g. to apply config changes
restart:
    {{locked_compose}} restart bridge

# Stop and remove the containers (the state dirs are kept)
down:
    {{locked_compose}} down

# Pull the published container images (default image source)
docker-pull:
    {{locked_compose}} pull

# Build the container images (local builds, see docker-compose.local.yml)
docker-build:
    {{locked_compose}} build

# Follow the container logs
logs *args:
    {{compose}} logs -f "$@"

# Run any docker compose command, e.g. `just compose ps`
compose *args:
    {{compose}} "$@"

# Run the helper CLI in a one-off bridge container, e.g. `just tgsb config validate`
tgsb *args:
    {{locked_compose}} run --rm --no-deps bridge "$@"

# Upgrade signal-cli to VERSION (default: latest release), with auto-rollback
signal-upgrade *args:
    {{upgrade_script}} upgrade "$@"

# Roll back signal-cli to the previous image (`--with-data BACKUP_DIR` restores data too)
signal-rollback *args:
    {{upgrade_script}} rollback "$@"

# Back up the signal-cli data, bridge data and config volumes into backups/ (`--keep N` prunes old ones)
backup *args:
    {{upgrade_script}} backup "$@"

# Delete all but the last N backups (`--keep N`, default 10)
prune-backups *args:
    {{upgrade_script}} prune-backups "$@"

# Show versions, service health and recent backups
status:
    {{upgrade_script}} status
