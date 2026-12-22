"""Tests for the persistent state layout of the docker compose setup.

All state lives in bind-mounted dirs under docker/state/, which compose must
never create itself, and the upgrade script and the justfile have to agree
on the same dirs.
"""

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
COMPOSE_TEXT = (ROOT / "docker-compose.yml").read_text()
SCRIPT_TEXT = (ROOT / "scripts" / "signal-cli-upgrade.sh").read_text()
JUSTFILE_TEXT = (ROOT / "justfile").read_text()

STATE_DIRS = {"signal-data", "bridge-data", "bridge-config"}

# Long syntax bind mounts: source, target and the bind options
BIND_RE = re.compile(
    r"- type: bind\n\s+source: (?P<source>\S+)\n\s+target: (?P<target>\S+)\n"
    r"\s+bind:\n\s+create_host_path: (?P<create>\S+)\n"
)


def bind_mounts() -> list[re.Match]:
    return list(BIND_RE.finditer(COMPOSE_TEXT))


def test_state_dirs_are_bind_mounted():
    mounts = {m["source"]: m["target"] for m in bind_mounts()}
    assert mounts == {
        "./docker/state/signal-data": "/var/lib/signal-cli",
        "./docker/state/bridge-config": "/config",
        "./docker/state/bridge-data": "/data",
    }


def test_state_dirs_are_never_created_by_compose():
    # A dir created by Docker would belong to root, not to the services' user
    assert all(m["create"] == "false" for m in bind_mounts())


def test_no_named_volumes():
    assert not re.search(r"^volumes:", COMPOSE_TEXT, re.M)
    assert not re.search(
        r"^\s+- (signal-data|bridge-data|bridge-config):", COMPOSE_TEXT, re.M
    )


def test_upgrade_script_backs_up_the_state_dirs():
    assert 'STATE_DIR="${ROOT_DIR}/docker/state"' in SCRIPT_TEXT
    match = re.search(r"^readonly BACKUP_VOLUMES=\(([^)]*)\)$", SCRIPT_TEXT, re.M)
    assert match
    assert set(match[1].split()) == STATE_DIRS


def test_justfile_checks_the_state_dirs():
    match = re.search(r'^state_dirs := "([^"]*)"$', JUSTFILE_TEXT, re.M)
    assert match
    assert set(match[1].split()) == {f"docker/state/{name}" for name in STATE_DIRS}


def test_state_dir_is_ignored():
    assert "docker/state/" in (ROOT / ".gitignore").read_text().splitlines()
    # The bridge build context is the project root; its .dockerignore is an
    # allowlist, which keeps the state (Signal keys) out of the build context
    dockerignore = (ROOT / ".dockerignore").read_text().splitlines()
    assert "*" in dockerignore
    assert not any(line.startswith("!docker") for line in dockerignore)
