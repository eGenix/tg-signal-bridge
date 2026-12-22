"""Tests for the image settings of the docker compose files.

The published images in docker-compose.yml have to follow the project
version and the pinned signal-cli version; the local build override has to
use local image names which are never pulled.
"""

import re
import tomllib
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
COMPOSE_FILE = ROOT / "docker-compose.yml"
LOCAL_COMPOSE_FILE = ROOT / "docker-compose.local.yml"
VERSION_FILE = ROOT / "docker" / "signal-cli" / "signal-cli.version"

# Image settings of the two services, as they appear in the compose files
SERVICE_RE = re.compile(
    r"^  (?P<name>[a-z][a-z-]*):\n(?P<body>(?:    .*\n|\s*\n)*)", re.M
)


def service_settings(path: Path) -> dict[str, dict[str, str]]:
    """Return the top-level image settings per service of a compose file."""
    text = path.read_text()
    services_part = text.split("\nservices:\n", 1)[1]
    # Up to the next top-level key, e.g. networks or volumes
    services_part = re.split(r"^\S", services_part, maxsplit=1, flags=re.M)[0]
    settings = {}
    for match in SERVICE_RE.finditer(services_part):
        values = {}
        for key in ("image", "pull_policy", "mem_limit", "memswap_limit"):
            found = re.search(rf"^    {key}: *\"?([^\"\n]+)\"?$", match["body"], re.M)
            if found:
                values[key] = found[1].strip()
        values["build"] = bool(re.search(r"^    build:", match["body"], re.M))
        settings[match["name"]] = values
    return settings


def project_version() -> str:
    """Return the project version from pyproject.toml."""
    with (ROOT / "pyproject.toml").open("rb") as file:
        return tomllib.load(file)["project"]["version"]


def pinned_signal_cli_version() -> str:
    """Return the pinned signal-cli version."""
    match = re.search(r"^SIGNAL_CLI_VERSION=(\S+)$", VERSION_FILE.read_text(), re.M)
    assert match, "SIGNAL_CLI_VERSION missing in the version file"
    return match[1]


@pytest.fixture(scope="module")
def published() -> dict[str, dict[str, str]]:
    return service_settings(COMPOSE_FILE)


@pytest.fixture(scope="module")
def local() -> dict[str, dict[str, str]]:
    return service_settings(LOCAL_COMPOSE_FILE)


def test_services_found(published, local):
    assert set(published) == {"signal-cli", "bridge"}
    assert set(local) == {"signal-cli", "bridge"}


def test_bridge_image_follows_project_version(published):
    assert published["bridge"]["image"] == (
        f"ghcr.io/egenix/tg-signal-bridge:{project_version()}"
    )


def test_signal_cli_image_follows_pin(published):
    assert published["signal-cli"]["image"] == (
        f"ghcr.io/egenix/tg-signal-bridge-signal-cli:{pinned_signal_cli_version()}"
    )


def test_published_images_are_pulled_not_built(published):
    for name, values in published.items():
        assert values["pull_policy"] == "missing", name
        assert not values["build"], name


def test_local_images_are_built_never_pulled(local):
    # The upgrade script expects this image name for signal-cli
    assert local["signal-cli"]["image"] == "tg-signal-bridge/signal-cli:current"
    assert local["bridge"]["image"].startswith("tg-signal-bridge/bridge:")
    for name, values in local.items():
        # Local names are not published; a pull would ask Docker Hub
        assert values["pull_policy"] == "never", name
        assert values["build"], name


def test_no_swap_by_default(published):
    """Both services default to memswap_limit = mem_limit (no swap)."""
    for name in ("signal-cli", "bridge"):
        settings = published[name]
        assert settings["memswap_limit"] == (
            f"${{TGSB_MEMSWAP_LIMIT:-{settings['mem_limit']}}}"
        ), name
