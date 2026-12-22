#!/usr/bin/env bash
#
# signal-cli upgrade, rollback and backup helper for tg-signal-bridge.
#
# Meant to be run non-interactively, e.g. monthly from cron or Ansible, from
# any working directory. All output goes to stderr with UTC timestamps.
#
# Images: tg-signal-bridge/signal-cli:current is what docker compose runs,
# :<version> tags each built version and :previous is the rollback target.
# This needs the local image builds of docker-compose.local.yml, enabled in
# .env with COMPOSE_FILE=docker-compose.yml:docker-compose.local.yml; upgrade
# refuses to run with the published images, rollback only restores data
# there (--with-data).
#
# The justfile runs the commands below as `just signal-upgrade`, `just
# signal-rollback`, `just backup`, `just prune-backups` and `just status`;
# the recipes pass their arguments on to the script.
#
# Usage:
#   signal-cli-upgrade.sh upgrade [VERSION | --pinned] [--force] [--keep N]
#       Upgrade signal-cli and restart what was running before:
#       - default: the latest GitHub release (or VERSION). The tarball is
#         downloaded, its SHA-256 is checked against the digest GitHub
#         publishes and its release signature against the pinned signing key,
#         then the new version + checksum are pinned in
#         docker/signal-cli/signal-cli.version. Use this from cron/Ansible on
#         a deployment which tracks upstream directly.
#       - --pinned: deploy exactly the version pinned in the repo (e.g. after
#         merging a reviewed update pull request and pulling the repo). Use
#         this from cron/Ansible on a deployment which follows the repo.
#       Steps: tag the running image as :previous, build the new image, stop
#       the stack, back up the state dirs, start the services which were running
#       and wait for signal-cli to become healthy. If the health check fails
#       (or the run is interrupted), the previous image is restored
#       automatically; the data backup is NOT restored. After a successful
#       upgrade, only the last N backups are kept (default: 10).
#       --force rebuilds even if the version is already deployed, or allows
#       a downgrade to an explicit older VERSION.
#   signal-cli-upgrade.sh rollback [--with-data BACKUP_DIR]
#       Restore the previous image (tagged :previous) and pin its version.
#       With --with-data, the data is also restored from BACKUP_DIR (a
#       backups/<timestamp> dir): the signal-cli data, the bridge data
#       (database) and the bridge config (bridge.toml) dirs. The current
#       data is backed up first. Restoring old Signal session state can break
#       sessions with other devices, so only do this if the new version
#       damaged the data. With the published images, only --with-data works
#       and restores the data alone; the image stays as configured.
#   signal-cli-upgrade.sh backup [--keep N]
#       Back up the signal-cli data, bridge data and bridge config dirs
#       into backups/<timestamp>/ (running services are stopped for
#       consistency and started again afterwards). With --keep, prune old
#       backups afterwards, keeping the last N.
#   signal-cli-upgrade.sh prune-backups [--keep N]
#       Delete all but the last N backups (default: 10). Only dirs named
#       <timestamp> or <timestamp>-pre-rollback directly in the backup dir
#       are considered.
#   signal-cli-upgrade.sh status
#       Show pinned version, available images, service health, latest
#       release and recent backups.
#
# Exit codes:
#   0  success (or nothing to do)
#   1  general error (missing tool, lock held, docker error, ...)
#   2  usage error
#   3  upgrade failed (health check, error or interrupt), automatic rollback
#      to the previous image succeeded
#   4  rollback failed (automatic or manual): manual intervention needed.
#      Check `just status` and the log; if the new version damaged the data,
#      run `just signal-rollback --with-data <backup dir from the log>`
#   5  download, checksum or signature verification failed (nothing changed)
#   6  image build failed (nothing changed)
#   7  backup failed (upgrade aborted, previous version restarted)
#   8  status: not all running services are healthy
#
# Health (rollback decision): only the Signal side counts. signal-cli has to
# report healthy (Docker health check: JSON-RPC version + listAccounts) and,
# if the bridge is running, `tgsb health --quick --only signal
# --started-after <restart>` has to succeed in the bridge container. Telegram outages or degraded pairs never
# trigger a rollback.
#
# Backups contain the Signal identity keys, the bridge database and the
# bridge config, so they are secrets: mode 0600 files in a 0700 dir. Not
# backed up: signal-cli's attachments, avatars and stickers dirs (caches) and
# the bridge's temporary media dir /data/media (decrypted media). A custom
# `media_dir` in bridge.toml should stay under /data/media or outside the
# bridge-data dir, otherwise it ends up in the backups.
#
# Locking: all runs (and the justfile recipes which build or start the stack)
# take an flock on .deploy.lock in the project dir. The file is created with
# mode 0600, so cron/Ansible and interactive use have to run as the same user.
#
# Environment:
#   COMPOSE_PROJECT_NAME   compose project name (default: tg-signal-bridge)
#   TGSB_BACKUP_DIR        backup root dir (default: <project>/backups)
#   TGSB_BACKUP_KEEP       backups kept after an upgrade or by prune-backups
#                          (default: 10)
#   TGSB_HEALTH_TIMEOUT    seconds to wait for healthy services (default: 300)
#   GITHUB_TOKEN           optional, avoids GitHub API rate limits (passed to
#                          curl via a private header file, not the command
#                          line)

set -Eeuo pipefail
umask 077

readonly SCRIPT_NAME="signal-cli-upgrade"
SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
ROOT_DIR="$(cd -- "${SCRIPT_DIR}/.." && pwd)"
readonly SCRIPT_DIR ROOT_DIR
readonly MAIN_PID="${BASHPID}"
readonly VERSION_FILE="${ROOT_DIR}/docker/signal-cli/signal-cli.version"
readonly SIGNING_KEY_FILE="${ROOT_DIR}/docker/signal-cli/signal-cli-release-key.asc"
# Shared with the justfile recipes which build or start the stack
readonly LOCK_FILE="${ROOT_DIR}/.deploy.lock"
readonly PROJECT="${COMPOSE_PROJECT_NAME:-tg-signal-bridge}"
readonly IMAGE_REPO="tg-signal-bridge/signal-cli"
readonly CURRENT_IMAGE="${IMAGE_REPO}:current"
readonly PREVIOUS_IMAGE="${IMAGE_REPO}:previous"
# Pinned version + checksum recorded inside the image by the Dockerfile
readonly IMAGE_PIN_FILE="/opt/signal-cli/signal-cli.version"
readonly LABEL_VERSION="tg-signal-bridge.signal-cli.version"
readonly LABEL_SHA256="tg-signal-bridge.signal-cli.sha256"
readonly BACKUP_ROOT="${TGSB_BACKUP_DIR:-${ROOT_DIR}/backups}"
readonly BACKUP_KEEP="${TGSB_BACKUP_KEEP:-10}"
readonly HEALTH_TIMEOUT="${TGSB_HEALTH_TIMEOUT:-300}"
# Backup dir names created by this script (the only ones prune deletes)
readonly BACKUP_NAME_RE='^[0-9]{8}T[0-9]{6}Z(-pre-rollback)?$'
readonly GITHUB_REPO="AsamK/signal-cli"
# Bind-mounted state dirs (see docker-compose.yml), owned by UID 10001
readonly STATE_DIR="${ROOT_DIR}/docker/state"
# State dirs which get backed up, one archive each
# (bridge-config holds bridge.toml: small, but needed for a restore)
readonly BACKUP_VOLUMES=(signal-data bridge-data bridge-config)

readonly EXIT_ERROR=1 EXIT_USAGE=2 EXIT_ROLLED_BACK=3 EXIT_ROLLBACK_FAILED=4
readonly EXIT_DOWNLOAD=5 EXIT_BUILD=6 EXIT_BACKUP=7 EXIT_UNHEALTHY=8

WORK_DIR=""
BRIDGE_TAG=""
# Epoch seconds of the last (re)start triggered by this script
LAST_START_EPOCH=0
# Name of a backup dir being written (removed if the run ends early) and
# the dir of the last completed backup
PARTIAL_BACKUP=""
BACKUP_RESULT=""
# Upgrade transaction state for the ERR/INT/TERM handler
UPGRADE_ACTIVE=0
UPGRADE_SERVICES=""
UPGRADE_HAVE_PREVIOUS=0
UPGRADE_VERSION_BACKUP=""
UPGRADE_BACKUP_DIR=""

# --- Helpers -------------------------------------------------------------------

log() {
    printf '%s [%s] %s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "${SCRIPT_NAME}" "$*" >&2
}

die() {
    local code="$1"
    shift
    log "ERROR: $*"
    exit "${code}"
}

cleanup() {
    if [[ "${BASHPID}" != "${MAIN_PID}" ]]; then
        return 0
    fi
    if [[ -n "${PARTIAL_BACKUP}" ]]; then
        log "removing incomplete backup dir ${BACKUP_ROOT}/${PARTIAL_BACKUP}"
        remove_backup_dir "${PARTIAL_BACKUP}" || true
        PARTIAL_BACKUP=""
    fi
    if [[ -n "${WORK_DIR}" && -d "${WORK_DIR}" ]]; then
        rm -rf -- "${WORK_DIR}"
    fi
    WORK_DIR=""
}

# INT/TERM outside of an upgrade transaction: exit, so that the EXIT trap
# cleans up (temp dir, incomplete backup dir)
default_traps() {
    trap - ERR
    trap 'exit 130' INT
    trap 'exit 143' TERM
}
trap cleanup EXIT
default_traps

make_work_dir() {
    if [[ -z "${WORK_DIR}" ]]; then
        WORK_DIR="$(mktemp -d "${TMPDIR:-/tmp}/${SCRIPT_NAME}.XXXXXX")"
    fi
}

usage() {
    sed -n '/^# Usage:/,/^# Environment:/p' "${BASH_SOURCE[0]}" | sed '$d' | sed 's/^# \{0,1\}//' >&2
}

require_tools() {
    local tool
    for tool in "$@"; do
        command -v "${tool}" >/dev/null 2>&1 || die "${EXIT_ERROR}" "required tool not found: ${tool}"
    done
}

check_settings() {
    # docker --mount cannot take a source path with a comma
    [[ "${STATE_DIR}" != *,* ]] || die "${EXIT_USAGE}" "the project path must not contain a comma: ${ROOT_DIR}"
    [[ "${HEALTH_TIMEOUT}" =~ ^[1-9][0-9]*$ ]] \
        || die "${EXIT_USAGE}" "TGSB_HEALTH_TIMEOUT must be a positive number of seconds"
    valid_keep "${BACKUP_KEEP}" || die "${EXIT_USAGE}" "TGSB_BACKUP_KEEP must be a positive number"
}

valid_keep() {
    [[ "$1" =~ ^[1-9][0-9]*$ ]]
}

valid_version() {
    [[ "$1" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]]
}

valid_sha256() {
    [[ "$1" =~ ^[0-9a-f]{64}$ ]]
}

# True if version $1 is older than version $2
version_lt() {
    [[ "$1" != "$2" && "$(printf '%s\n%s\n' "$1" "$2" | sort -V | head -n 1)" == "$1" ]]
}

pyproject_version() {
    sed -n 's/^version *= *"\([^"]*\)".*/\1/p' "${ROOT_DIR}/pyproject.toml" | head -n 1
}

# Tag of the bridge image the existing bridge container uses, so that a
# signal-cli upgrade never rebuilds or swaps the bridge image; falls back to
# the project version
detect_bridge_tag() {
    local cid image
    BRIDGE_TAG="$(pyproject_version)"
    cid="$(BRIDGE_VERSION="${BRIDGE_TAG}" compose ps -a -q bridge 2>/dev/null | head -n 1 || true)"
    if [[ -n "${cid}" ]]; then
        image="$(docker inspect --format '{{ .Config.Image }}' "${cid}" 2>/dev/null || true)"
        if [[ "${image}" == tg-signal-bridge/bridge:* ]]; then
            BRIDGE_TAG="${image##*:}"
        fi
    fi
}

# docker compose with the pinned versions exported, so that builds record
# them as image labels (the Dockerfile cross-checks them with the version file).
# It runs in the project dir, where compose finds docker-compose.yml and the
# COMPOSE_FILE setting of .env, whose relative paths resolve against the
# working dir.
compose() {
    (
        cd -- "${ROOT_DIR}" || exit 1
        BRIDGE_VERSION="${BRIDGE_VERSION:-${BRIDGE_TAG:-$(pyproject_version)}}" \
            SIGNAL_CLI_VERSION="$(pinned SIGNAL_CLI_VERSION)" \
            SIGNAL_CLI_SHA256="$(pinned SIGNAL_CLI_SHA256)" \
            docker compose \
            --project-name "${PROJECT}" \
            --project-directory "${ROOT_DIR}" \
            "$@"
    )
}

# Image the signal-cli service runs, as configured (empty if unknown)
configured_image() {
    compose config --images signal-cli 2>/dev/null | head -n 1 || true
}

# True if the stack runs the locally built images; dies if the configured
# image cannot be determined
uses_local_images() {
    local image
    image="$(configured_image)"
    [[ -n "${image}" ]] || die "${EXIT_ERROR}" \
        "cannot determine the signal-cli image: docker compose config failed (check .env)"
    [[ "${image}" == "${CURRENT_IMAGE}" ]]
}

# Upgrades and image rollbacks build and retag local images, so the stack
# has to run them; with the published images, compose would keep using those
require_local_images() {
    local image
    uses_local_images && return 0
    image="$(configured_image)"
    die "${EXIT_ERROR}" \
        "signal-cli is configured to run ${image}, not ${CURRENT_IMAGE};" \
        "enable local builds with COMPOSE_FILE=docker-compose.yml:docker-compose.local.yml in .env"
}

acquire_lock() {
    require_tools flock
    exec 9>"${LOCK_FILE}"
    flock -n 9 || die "${EXIT_ERROR}" "another deployment operation holds ${LOCK_FILE}"
}

ensure_backup_root() {
    mkdir -p -- "${BACKUP_ROOT}"
    chmod 0700 -- "${BACKUP_ROOT}"
}

# Read KEY from the version file (without sourcing it)
pinned() {
    sed -n "s/^$1=\(.*\)$/\1/p" "${VERSION_FILE}" | tail -n 1
}

read_pinned() {
    [[ -f "${VERSION_FILE}" ]] || die "${EXIT_ERROR}" "version file not found: ${VERSION_FILE}"
    PINNED_VERSION="$(pinned SIGNAL_CLI_VERSION)"
    PINNED_SHA256="$(pinned SIGNAL_CLI_SHA256)"
    valid_version "${PINNED_VERSION}" || die "${EXIT_ERROR}" "invalid SIGNAL_CLI_VERSION in ${VERSION_FILE}"
    valid_sha256 "${PINNED_SHA256}" || die "${EXIT_ERROR}" "invalid SIGNAL_CLI_SHA256 in ${VERSION_FILE}"
}

# Atomically update version + checksum in the version file, keeping all
# other lines (comments, signing key)
write_pinned() {
    local version="$1" sha256="$2" tmp
    valid_version "${version}" || die "${EXIT_ERROR}" "refusing to pin invalid version: ${version}"
    valid_sha256 "${sha256}" || die "${EXIT_ERROR}" "refusing to pin invalid checksum: ${sha256}"
    tmp="$(mktemp "${VERSION_FILE}.XXXXXX")"
    sed -e "s/^SIGNAL_CLI_VERSION=.*/SIGNAL_CLI_VERSION=${version}/" \
        -e "s/^SIGNAL_CLI_SHA256=.*/SIGNAL_CLI_SHA256=${sha256}/" \
        "${VERSION_FILE}" >"${tmp}"
    chmod 0644 -- "${tmp}"
    mv -f -- "${tmp}" "${VERSION_FILE}"
    log "pinned signal-cli ${version} (sha256 ${sha256})"
}

image_exists() {
    docker image inspect "$1" >/dev/null 2>&1
}

image_label() {
    docker image inspect --format "{{ index .Config.Labels \"$2\" }}" "$1"
}

# Print the signal-cli version and checksum an image was built with, as
# "VERSION SHA256" (from the labels, else from the pin file in the image)
image_pin() {
    local image="$1" version sha256 content
    version="$(image_label "${image}" "${LABEL_VERSION}" 2>/dev/null || true)"
    sha256="$(image_label "${image}" "${LABEL_SHA256}" 2>/dev/null || true)"
    if ! valid_version "${version}" || ! valid_sha256 "${sha256}"; then
        content="$(docker run --rm --network none --read-only --entrypoint cat \
            "${image}" "${IMAGE_PIN_FILE}" 2>/dev/null)" || return 1
        version="$(printf '%s\n' "${content}" | sed -n 's/^SIGNAL_CLI_VERSION=\(.*\)$/\1/p')"
        sha256="$(printf '%s\n' "${content}" | sed -n 's/^SIGNAL_CLI_SHA256=\(.*\)$/\1/p')"
    fi
    if ! valid_version "${version}" || ! valid_sha256 "${sha256}"; then
        return 1
    fi
    printf '%s %s' "${version}" "${sha256}"
}

tag_image() {
    if docker tag "$1" "$2"; then
        return 0
    fi
    if ((UPGRADE_ACTIVE)); then
        log "docker tag $1 $2 failed"
        upgrade_rollback
    fi
    die "${EXIT_ERROR}" "docker tag $1 $2 failed"
}

github_api() {
    local args=(-fsSL --proto '=https' --retry 3 --max-time 60
        -H "Accept: application/vnd.github+json")
    if [[ -n "${GITHUB_TOKEN:-}" ]]; then
        make_work_dir
        # printf is a builtin: the token never shows up in the process list
        printf 'Authorization: Bearer %s\n' "${GITHUB_TOKEN}" >"${WORK_DIR}/github-auth"
        args+=(-H "@${WORK_DIR}/github-auth")
    fi
    curl "${args[@]}" "https://api.github.com/repos/${GITHUB_REPO}/$1"
}

latest_release() {
    local json tag
    json="$(github_api releases/latest)" || return 1
    tag="$(printf '%s' "${json}" | grep -o '"tag_name": *"[^"]*"' | head -n 1 \
        | sed 's/.*"v\{0,1\}\([^"]*\)"$/\1/')"
    valid_version "${tag}" || return 1
    printf '%s' "${tag}"
}

# SHA-256 digest GitHub publishes for a release asset (empty if unknown)
github_digest() {
    local version="$1" asset="$2" json
    json="$(github_api "releases/tags/v${version}")" || return 1
    if command -v jq >/dev/null 2>&1; then
        printf '%s' "${json}" | jq -r --arg n "${asset}" \
            '.assets[] | select(.name == $n) | .digest // empty' | sed -n 's/^sha256://p'
    else
        printf '%s' "${json}" | python3 -I -c '
import json, sys
for a in json.load(sys.stdin).get("assets", []):
    if a.get("name") == sys.argv[1] and (a.get("digest") or "").startswith("sha256:"):
        print(a["digest"][7:])
' "${asset}"
    fi
}

# Verify the detached signature $2 of file $1 with the pinned release key
verify_signature() {
    local file="$1" signature="$2" fingerprint gnupghome key_fprs
    fingerprint="$(pinned SIGNAL_CLI_SIGNING_KEY)"
    [[ "${fingerprint}" =~ ^[0-9A-F]{40}$ ]] \
        || die "${EXIT_ERROR}" "invalid SIGNAL_CLI_SIGNING_KEY in ${VERSION_FILE}"
    [[ -f "${SIGNING_KEY_FILE}" ]] || die "${EXIT_ERROR}" "signing key not found: ${SIGNING_KEY_FILE}"
    gnupghome="${WORK_DIR}/gnupg"
    mkdir -m 0700 -- "${gnupghome}"
    key_fprs="$(GNUPGHOME="${gnupghome}" gpg --batch --with-colons --show-keys \
        "${SIGNING_KEY_FILE}" 2>/dev/null | awk -F: '$1 == "pub" { p = 1; next } p && $1 == "fpr" { print $10; p = 0 }')"
    [[ "${key_fprs}" == "${fingerprint}" ]] \
        || die "${EXIT_DOWNLOAD}" "${SIGNING_KEY_FILE} does not contain exactly the pinned key ${fingerprint}"
    GNUPGHOME="${gnupghome}" gpg --batch --quiet --import "${SIGNING_KEY_FILE}" 2>/dev/null \
        || die "${EXIT_DOWNLOAD}" "importing the signing key failed"
    # VALIDSIG <sig fpr> ... <primary key fpr> (last field)
    if ! GNUPGHOME="${gnupghome}" gpg --batch --status-fd 1 --verify "${signature}" "${file}" 2>/dev/null \
        | awk -v fpr="${fingerprint}" '$1 == "[GNUPG:]" && $2 == "VALIDSIG" && $NF == fpr { ok = 1 } END { exit !ok }'; then
        die "${EXIT_DOWNLOAD}" "release signature of $(basename -- "${file}") is not valid for key ${fingerprint}"
    fi
    log "release signature verified (key ${fingerprint})"
}

# Download the release tarball + signature into WORK_DIR, verify both and
# print the SHA-256
fetch_checksum() {
    local version="$1" asset base file sha256 published
    asset="signal-cli-${version}.tar.gz"
    base="https://github.com/${GITHUB_REPO}/releases/download/v${version}"
    file="${WORK_DIR}/${asset}"
    log "downloading ${base}/${asset}"
    curl -fsSL --proto '=https' --retry 3 --max-time 900 -o "${file}" "${base}/${asset}" \
        || die "${EXIT_DOWNLOAD}" "download failed: ${base}/${asset}"
    curl -fsSL --proto '=https' --retry 3 --max-time 60 -o "${file}.asc" "${base}/${asset}.asc" \
        || die "${EXIT_DOWNLOAD}" "download failed: ${base}/${asset}.asc"
    sha256="$(sha256sum "${file}" | cut -d ' ' -f 1)"
    valid_sha256 "${sha256}" || die "${EXIT_DOWNLOAD}" "could not compute checksum of ${asset}"
    published="$(github_digest "${version}" "${asset}")" \
        || die "${EXIT_DOWNLOAD}" "could not fetch the release metadata of v${version}"
    [[ -n "${published}" ]] || die "${EXIT_DOWNLOAD}" "GitHub publishes no digest for ${asset}"
    [[ "${published}" == "${sha256}" ]] \
        || die "${EXIT_DOWNLOAD}" "checksum mismatch for ${asset}: computed ${sha256}, published ${published}"
    log "checksum matches the digest published on GitHub"
    verify_signature "${file}" "${file}.asc"
    # Only look into the archive after it has been verified
    tar -tzf "${file}" >/dev/null 2>&1 \
        || die "${EXIT_DOWNLOAD}" "downloaded file is not a valid tarball: ${asset}"
    rm -f -- "${file}" "${file}.asc"
    printf '%s' "${sha256}"
}

# Image with tar + sh used for throwaway backup/restore containers
helper_image() {
    local candidate
    for candidate in "${CURRENT_IMAGE}" "${PREVIOUS_IMAGE}" \
        "tg-signal-bridge/bridge:${BRIDGE_TAG}" "$(configured_image)"; do
        if image_exists "${candidate}"; then
            printf '%s' "${candidate}"
            return 0
        fi
    done
    return 1
}

running_services() {
    compose ps --status running --services 2>/dev/null || true
}

has_service() {
    local list="$1" service="$2" s
    for s in ${list}; do
        [[ "${s}" == "${service}" ]] && return 0
    done
    return 1
}

start_services() {
    if [[ -z "$1" ]]; then
        return 0
    fi
    LAST_START_EPOCH="$(date +%s)"
    # shellcheck disable=SC2086 # word splitting intended
    compose up -d --no-build $1
}

container_running() {
    local cid
    cid="$(compose ps -q "$1" 2>/dev/null || true)"
    [[ -n "${cid}" && "$(docker inspect --format '{{ .State.Running }}' "${cid}" 2>/dev/null)" == true ]]
}

container_health() {
    local cid
    cid="$(compose ps -q "$1" 2>/dev/null || true)"
    if [[ -z "${cid}" ]]; then
        echo missing
        return 0
    fi
    docker inspect --format \
        '{{ if .State.Health }}{{ .State.Health.Status }}{{ else }}{{ .State.Status }}{{ end }}' \
        "${cid}" 2>/dev/null || echo missing
}

# Wait until the Signal side is healthy (rollback decision).
#
# - signal-cli: Docker health status (JSON-RPC version + listAccounts)
# - bridge (only if in $1, the services which were started):
#   `tgsb health --quick --only signal --started-after <restart epoch>`, run
#   in the bridge container: 0 = healthy (also with degraded pairs); any
#   other result (4 = not checked yet since the restart, ...) is retried until
#   the deadline, which alone decides a failure.
#   The bridge's own Docker health also covers Telegram and is deliberately
#   not used: a Telegram outage must not trigger a rollback.
wait_healthy() {
    local services="$1" deadline status rc last
    deadline=$((SECONDS + HEALTH_TIMEOUT))
    if [[ -z "${services}" ]]; then
        return 0
    fi
    log "waiting for signal-cli to become healthy (timeout ${HEALTH_TIMEOUT}s)"
    while :; do
        status="$(container_health signal-cli)"
        case "${status}" in
            healthy)
                log "signal-cli is healthy"
                break
                ;;
            unhealthy)
                log "signal-cli is unhealthy"
                compose logs --no-color --tail 30 signal-cli >&2 || true
                return 1
                ;;
        esac
        if ((SECONDS >= deadline)); then
            log "signal-cli did not become healthy in time (last status: ${status})"
            compose logs --no-color --tail 30 signal-cli >&2 || true
            return 1
        fi
        sleep 5
    done
    if has_service "${services}" bridge; then
        log "waiting for the bridge to report the Signal side as healthy"
        last="bridge container not running"
        while :; do
            if container_running bridge; then
                rc=0
                last="$(compose exec -T bridge tgsb health --quick --only signal \
                    --started-after "${LAST_START_EPOCH}" 2>&1)" || rc=$?
                if ((rc == 0)); then
                    log "the bridge reports the Signal side as healthy"
                    break
                fi
                # 4 = not checked yet since the restart; any other failure
                # may be transient too: only the deadline decides
                last="exit ${rc}: ${last//$'\n'/ | }"
            fi
            if ((SECONDS >= deadline)); then
                log "the bridge did not report the Signal side as healthy in time (last result: ${last})"
                compose logs --no-color --tail 30 bridge >&2 || true
                return 1
            fi
            sleep 5
        done
    fi
}

# Paths (relative to the volume root) never backed up, per volume:
# signal-cli media caches and the bridge's temporary media dir (decrypted
# media, default media_dir /data/media)
volume_excludes() {
    case "$1" in
        signal-data) echo "attachments avatars stickers" ;;
        bridge-data) echo "media" ;;
        *) echo "" ;;
    esac
}

# Delete a backup dir in BACKUP_ROOT (only names matching BACKUP_NAME_RE)
remove_backup_dir() {
    local name="$1"
    if [[ -z "${name}" || ! "${name}" =~ ${BACKUP_NAME_RE} ]]; then
        log "refusing to remove unexpected backup dir name: ${name}"
        return 1
    fi
    if [[ -d "${BACKUP_ROOT:?}/${name}" ]]; then
        rm -rf -- "${BACKUP_ROOT:?}/${name}"
    fi
}

# Back up one volume into file $2, excluding the paths in $3 (space
# separated, relative to the volume root), and verify the archive
backup_volume() {
    local volume="$1" file="$2" excludes="$3" helper vname path args=()
    helper="$(helper_image)" || {
        log "no local image available for the backup container"
        return 1
    }
    vname="${STATE_DIR}/${volume}"
    if [[ ! -d "${vname}" ]]; then
        log "state dir ${vname} does not exist"
        return 1
    fi
    for path in ${excludes}; do
        args+=("--exclude=./${path}")
    done
    log "backing up ${vname} to ${file}"
    if ! docker run --rm --network none --user 0:0 \
        --cap-drop ALL --cap-add DAC_READ_SEARCH \
        --read-only --entrypoint tar \
        --mount "type=bind,source=${vname},target=/source,readonly" \
        "${helper}" -czf - --numeric-owner "${args[@]}" -C /source . >"${file}"; then
        log "backup of ${vname} failed"
        return 1
    fi
    chmod 0600 -- "${file}"
    if ! tar -tzf "${file}" >"${file}.list" 2>/dev/null; then
        rm -f -- "${file}.list"
        log "backup archive ${file} is not readable"
        return 1
    fi
    for path in ${excludes}; do
        if grep -q -E "^(\./)?${path}(/|$)" "${file}.list"; then
            rm -f -- "${file}.list"
            log "backup archive ${file} contains excluded path ${path}/"
            return 1
        fi
    done
    rm -f -- "${file}.list"
}

# Back up all BACKUP_VOLUMES into a new timestamped dir and set
# BACKUP_RESULT to it. Runs in the main shell (not in a command
# substitution), so that a failure, error or INT/TERM removes the incomplete
# dir (PARTIAL_BACKUP, see cleanup). Services should be stopped by the
# caller. $1: optional name suffix, $2/$3: signal-cli version/checksum the
# data belongs to.
backup_volumes() {
    local suffix="$1" version="$2" sha256="$3" name dir volume
    BACKUP_RESULT=""
    ensure_backup_root
    name="$(date -u +%Y%m%dT%H%M%SZ)${suffix}"
    dir="${BACKUP_ROOT}/${name}"
    if ! mkdir -m 0700 -- "${dir}"; then
        log "cannot create backup dir ${dir}"
        return 1
    fi
    PARTIAL_BACKUP="${name}"
    for volume in "${BACKUP_VOLUMES[@]}"; do
        if ! backup_volume "${volume}" "${dir}/${volume}.tar.gz" "$(volume_excludes "${volume}")"; then
            log "backup failed, removing incomplete backup dir ${dir}"
            remove_backup_dir "${name}" || true
            PARTIAL_BACKUP=""
            return 1
        fi
    done
    # Record the signal-cli version the data belongs to
    printf 'SIGNAL_CLI_VERSION=%s\nSIGNAL_CLI_SHA256=%s\n' "${version}" "${sha256}" \
        >"${dir}/signal-cli.version"
    PARTIAL_BACKUP=""
    BACKUP_RESULT="${dir}"
    log "backup complete: ${dir}"
}

# Delete old attachments in the signal-data volume which are hidden under
# the attachments tmpfs mount (e.g. from before the tmpfs was introduced);
# the stack has to be stopped
clean_hidden_attachments() {
    local helper vname="${STATE_DIR}/signal-data"
    helper="$(helper_image)" || return 1
    docker run --rm --network none --user 10001:10001 --cap-drop ALL --read-only \
        --entrypoint sh --mount "type=bind,source=${vname},target=/target" "${helper}" \
        -c 'if [ -d /target/attachments ]; then find /target/attachments -xdev -mindepth 1 -delete; fi'
}

restore_volumes() {
    local dir="$1" helper volume vname file
    helper="$(helper_image)" || die "${EXIT_ROLLBACK_FAILED}" "no local image available for the restore container"
    for volume in "${BACKUP_VOLUMES[@]}"; do
        vname="${STATE_DIR}/${volume}"
        file="${dir}/${volume}.tar.gz"
        if [[ ! -f "${file}" ]]; then
            log "no backup of ${volume} in ${dir}, leaving ${vname} unchanged"
            continue
        fi
        tar -tzf "${file}" >/dev/null 2>&1 || die "${EXIT_ROLLBACK_FAILED}" "backup archive ${file} is not readable"
        [[ -d "${vname}" ]] || die "${EXIT_ROLLBACK_FAILED}" \
            "state dir ${vname} does not exist (create it owned by 10001, see docker-compose.yml)"
        log "restoring ${vname} from ${file}"
        docker run --rm -i --network none --user 0:0 \
            --cap-drop ALL --cap-add CHOWN --cap-add DAC_OVERRIDE --cap-add FOWNER \
            --read-only --entrypoint sh \
            --mount "type=bind,source=${vname},target=/target" \
            "${helper}" -c 'find /target -xdev -mindepth 1 -delete && tar -xzpf - --numeric-owner -C /target' \
            <"${file}" || die "${EXIT_ROLLBACK_FAILED}" "restore of ${vname} failed"
    done
}

# Delete all but the newest $1 backup dirs
prune_backups() {
    local keep="$1" name names=() count i
    valid_keep "${keep}" || die "${EXIT_USAGE}" "--keep needs a positive number, got: ${keep}"
    [[ -d "${BACKUP_ROOT}" ]] || return 0
    while IFS= read -r name; do
        if [[ -n "${name}" && "${name}" =~ ${BACKUP_NAME_RE} ]]; then
            names+=("${name}")
        fi
    done < <(find "${BACKUP_ROOT}" -mindepth 1 -maxdepth 1 -type d -printf '%f\n' | LC_ALL=C sort)
    count="${#names[@]}"
    if ((count <= keep)); then
        log "${count} backup(s) present, keeping all (keep ${keep})"
        return 0
    fi
    for ((i = 0; i < count - keep; i++)); do
        log "removing old backup ${BACKUP_ROOT}/${names[i]}"
        remove_backup_dir "${names[i]}"
    done
    log "kept the last ${keep} backup(s)"
}

# Restore the :previous image as :current and pin its version; does not
# start anything
pin_previous_image() {
    local pin version sha256
    image_exists "${PREVIOUS_IMAGE}" || {
        log "no previous image (${PREVIOUS_IMAGE}) found (removed by 'docker image prune -a'?)"
        return 1
    }
    pin="$(image_pin "${PREVIOUS_IMAGE}")" || {
        log "cannot determine the signal-cli version of ${PREVIOUS_IMAGE}"
        return 1
    }
    version="${pin% *}"
    sha256="${pin#* }"
    docker tag "${PREVIOUS_IMAGE}" "${CURRENT_IMAGE}" || return 1
    docker tag "${PREVIOUS_IMAGE}" "${IMAGE_REPO}:${version}" || return 1
    log "tagged ${PREVIOUS_IMAGE} (signal-cli ${version}) as ${CURRENT_IMAGE}"
    write_pinned "${version}" "${sha256}"
}

# Image-only rollback + restart of $1; returns non-zero on failure
rollback_image() {
    local services="$1"
    pin_previous_image || return 1
    start_services "${services}" || return 1
    wait_healthy "${services}"
}

manual_hint() {
    local dir="${1:-}"
    if [[ -n "${dir}" ]]; then
        log "HINT: check 'just status' ('$(basename -- "$0") status') and the log above; if the new version damaged the data, run 'just signal-rollback --with-data ${dir}' ('$(basename -- "$0") rollback --with-data ${dir}')"
    else
        log "HINT: check 'just status' ('$(basename -- "$0") status') and the log above"
    fi
}

# Automatic image rollback after a failed upgrade; exits 3 or 4
upgrade_rollback() {
    UPGRADE_ACTIVE=0
    default_traps
    if ((UPGRADE_HAVE_PREVIOUS == 0)); then
        log "no previous image to roll back to; starting what was running with the current image"
        start_services "${UPGRADE_SERVICES}" || log "WARNING: starting the services failed"
        manual_hint "${UPGRADE_BACKUP_DIR}"
        exit "${EXIT_ROLLBACK_FAILED}"
    fi
    log "rolling back to the previous signal-cli image (data unchanged)"
    if rollback_image "${UPGRADE_SERVICES}"; then
        log "automatic rollback succeeded, now on signal-cli $(pinned SIGNAL_CLI_VERSION)${UPGRADE_BACKUP_DIR:+; data backup kept in ${UPGRADE_BACKUP_DIR}}"
        exit "${EXIT_ROLLED_BACK}"
    fi
    log "ERROR: automatic rollback FAILED, manual intervention needed"
    manual_hint "${UPGRADE_BACKUP_DIR}"
    exit "${EXIT_ROLLBACK_FAILED}"
}

# ERR/INT/TERM handler while an upgrade changes images, pin or services
on_upgrade_abort() {
    local rc="$1" what="$2"
    # Command substitutions inherit the ERR trap: only act in the main shell
    if [[ "${BASHPID}" != "${MAIN_PID}" ]]; then
        exit "${rc}"
    fi
    default_traps
    if ((UPGRADE_ACTIVE == 0)); then
        exit "${rc}"
    fi
    log "UPGRADE ABORTED (${what}, status ${rc})"
    if [[ -n "${PARTIAL_BACKUP}" ]]; then
        log "removing incomplete backup dir ${BACKUP_ROOT}/${PARTIAL_BACKUP}"
        remove_backup_dir "${PARTIAL_BACKUP}" || true
        PARTIAL_BACKUP=""
    fi
    upgrade_rollback
}

# --- Commands -------------------------------------------------------------------

cmd_upgrade() {
    local target="" pinned_mode=0 force=0 keep="${BACKUP_KEEP}" sha256 old_pin
    local old_version old_sha256 services backup_dir
    while (($#)); do
        case "$1" in
            --pinned) pinned_mode=1 ;;
            --force) force=1 ;;
            --keep)
                [[ $# -ge 2 ]] || die "${EXIT_USAGE}" "--keep needs a number"
                keep="$2"
                shift
                ;;
            -h | --help) usage; exit 0 ;;
            -*) usage; die "${EXIT_USAGE}" "unknown option: $1" ;;
            *)
                [[ -z "${target}" ]] || die "${EXIT_USAGE}" "only one VERSION allowed"
                target="${1#v}"
                ;;
        esac
        shift
    done
    if ((pinned_mode)) && [[ -n "${target}" ]]; then
        die "${EXIT_USAGE}" "--pinned and VERSION are mutually exclusive"
    fi
    valid_keep "${keep}" || die "${EXIT_USAGE}" "--keep needs a positive number, got: ${keep}"
    require_tools docker tar
    if ((pinned_mode == 0)); then
        require_tools curl sha256sum gpg awk
        command -v jq >/dev/null 2>&1 || command -v python3 >/dev/null 2>&1 \
            || die "${EXIT_ERROR}" "jq or python3 is needed to read the GitHub release metadata"
    fi
    acquire_lock
    read_pinned
    require_local_images
    detect_bridge_tag
    make_work_dir

    # What is deployed now (the rollback target)
    if image_exists "${CURRENT_IMAGE}"; then
        old_pin="$(image_pin "${CURRENT_IMAGE}")" \
            || die "${EXIT_ERROR}" "cannot determine the signal-cli version of ${CURRENT_IMAGE}"
    elif ((pinned_mode)); then
        old_pin=""
    else
        log "${CURRENT_IMAGE} not found, building the pinned version ${PINNED_VERSION} first"
        compose build signal-cli || die "${EXIT_BUILD}" "building the current image failed"
        old_pin="$(image_pin "${CURRENT_IMAGE}")" \
            || die "${EXIT_ERROR}" "cannot determine the signal-cli version of ${CURRENT_IMAGE}"
    fi
    old_version="${old_pin% *}"
    old_sha256="${old_pin#* }"

    if ((pinned_mode)); then
        target="${PINNED_VERSION}"
        sha256="${PINNED_SHA256}"
        if [[ "${old_pin}" == "${target} ${sha256}" && "${force}" -eq 0 ]]; then
            log "signal-cli ${target} (repo pin) is already deployed, nothing to do"
            exit 0
        fi
        if [[ -n "${old_version}" ]] && version_lt "${target}" "${old_version}" && ((force == 0)); then
            die "${EXIT_USAGE}" "repo pin ${target} is older than the deployed ${old_version}; refusing to downgrade without --force"
        fi
    else
        if [[ -z "${target}" ]]; then
            target="$(latest_release)" || die "${EXIT_DOWNLOAD}" "could not determine the latest signal-cli release"
            log "latest signal-cli release: ${target}"
            if version_lt "${target}" "${old_version}"; then
                log "deployed signal-cli ${old_version} is newer than the latest release, nothing to do"
                exit 0
            fi
        fi
        valid_version "${target}" || die "${EXIT_USAGE}" "invalid version: ${target}"
        if [[ "${target}" == "${old_version}" && "${PINNED_VERSION}" == "${old_version}" && "${force}" -eq 0 ]]; then
            log "signal-cli ${target} is already deployed, nothing to do"
            exit 0
        fi
        if version_lt "${target}" "${old_version}" && ((force == 0)); then
            die "${EXIT_USAGE}" "refusing to downgrade ${old_version} -> ${target} without --force"
        fi
        sha256="$(fetch_checksum "${target}")"
    fi
    log "upgrading signal-cli ${old_version:-none} -> ${target}"

    # --- Transaction: from here on, failures roll back automatically ---
    services="$(running_services)"
    UPGRADE_SERVICES="${services}"
    UPGRADE_VERSION_BACKUP="${WORK_DIR}/signal-cli.version.orig"
    cp -- "${VERSION_FILE}" "${UPGRADE_VERSION_BACKUP}"
    if [[ -n "${old_pin}" && "${old_pin}" == "${target} ${sha256}" ]]; then
        # Forced rebuild of the deployed version: keep the existing rollback
        # target instead of overwriting it with the same version
        if image_exists "${PREVIOUS_IMAGE}"; then
            UPGRADE_HAVE_PREVIOUS=1
        fi
        log "rebuilding the deployed signal-cli ${old_version}, keeping ${PREVIOUS_IMAGE}"
    elif [[ -n "${old_pin}" ]]; then
        tag_image "${CURRENT_IMAGE}" "${IMAGE_REPO}:${old_version}"
        tag_image "${CURRENT_IMAGE}" "${PREVIOUS_IMAGE}"
        UPGRADE_HAVE_PREVIOUS=1
        log "tagged ${CURRENT_IMAGE} (signal-cli ${old_version}) as ${PREVIOUS_IMAGE}"
    else
        log "WARNING: no deployed image, an automatic rollback will not be possible"
    fi
    UPGRADE_ACTIVE=1
    trap 'on_upgrade_abort $? error' ERR
    trap 'on_upgrade_abort 130 SIGINT' INT
    trap 'on_upgrade_abort 143 SIGTERM' TERM

    [[ "${PINNED_VERSION} ${PINNED_SHA256}" == "${target} ${sha256}" ]] || write_pinned "${target}" "${sha256}"
    if ! compose build signal-cli; then
        UPGRADE_ACTIVE=0
        default_traps
        cp -- "${UPGRADE_VERSION_BACKUP}" "${VERSION_FILE}"
        if ((UPGRADE_HAVE_PREVIOUS)); then
            docker tag "${PREVIOUS_IMAGE}" "${CURRENT_IMAGE}" || true
        fi
        die "${EXIT_BUILD}" "building signal-cli ${target} failed, nothing changed"
    fi
    tag_image "${CURRENT_IMAGE}" "${IMAGE_REPO}:${target}"

    if [[ -n "${services}" ]]; then
        log "stopping services for the backup"
        if ! compose stop; then
            log "stopping the services failed"
            upgrade_rollback
        fi
    fi
    if ! backup_volumes "" "${old_version:-${target}}" "${old_sha256:-${sha256}}"; then
        UPGRADE_ACTIVE=0
        default_traps
        cp -- "${UPGRADE_VERSION_BACKUP}" "${VERSION_FILE}"
        if ((UPGRADE_HAVE_PREVIOUS)); then
            docker tag "${PREVIOUS_IMAGE}" "${CURRENT_IMAGE}" || true
        fi
        start_services "${services}" || true
        die "${EXIT_BACKUP}" "backup failed, upgrade aborted, still on signal-cli ${old_version:-none}"
    fi
    backup_dir="${BACKUP_RESULT}"
    UPGRADE_BACKUP_DIR="${backup_dir}"
    clean_hidden_attachments || log "WARNING: cleaning old attachments in the signal-data dir failed"

    if [[ -z "${services}" ]]; then
        UPGRADE_ACTIVE=0
        default_traps
        log "the stack was not running; leaving it stopped (health not checked)"
        log "upgrade to signal-cli ${target} prepared (backup: ${backup_dir})"
        prune_backups "${keep}"
        exit 0
    fi

    log "starting services with signal-cli ${target}: ${services//$'\n'/ }"
    if start_services "${services}" && wait_healthy "${services}"; then
        UPGRADE_ACTIVE=0
        default_traps
        log "upgrade to signal-cli ${target} succeeded (backup: ${backup_dir})"
        prune_backups "${keep}"
        exit 0
    fi
    log "UPGRADE FAILED: the Signal side is not healthy with signal-cli ${target}"
    upgrade_rollback
}

cmd_rollback() {
    local data_dir="" backup_version prev_pin prev_version services volume found=0
    local local_images=1 image pin version sha256
    while (($#)); do
        case "$1" in
            --with-data)
                [[ $# -ge 2 && -n "$2" ]] || die "${EXIT_USAGE}" "--with-data needs a BACKUP_DIR"
                data_dir="$2"
                shift
                ;;
            -h | --help) usage; exit 0 ;;
            *) usage; die "${EXIT_USAGE}" "unknown argument: $1" ;;
        esac
        shift
    done
    require_tools docker tar
    acquire_lock
    read_pinned
    # With the published images, only the data can be restored
    if [[ -z "${data_dir}" ]]; then
        require_local_images
    elif ! uses_local_images; then
        local_images=0
    fi
    detect_bridge_tag
    services="$(running_services)"

    if [[ -z "${data_dir}" ]]; then
        log "rolling back to the previous signal-cli image (data unchanged)"
        rollback_image "${services}" || { manual_hint; die "${EXIT_ROLLBACK_FAILED}" "rollback failed"; }
        log "rollback succeeded, now on signal-cli $(pinned SIGNAL_CLI_VERSION)"
        exit 0
    fi

    [[ -d "${data_dir}" ]] || die "${EXIT_USAGE}" "backup dir not found: ${data_dir}"
    data_dir="$(cd -- "${data_dir}" && pwd)"
    for volume in "${BACKUP_VOLUMES[@]}"; do
        if [[ -f "${data_dir}/${volume}.tar.gz" ]]; then
            found=1
        fi
    done
    ((found)) || die "${EXIT_USAGE}" "no state dir backups found in ${data_dir}"
    # Version of the current data, for the safety backup, and the version
    # the restored data will run with
    version="${PINNED_VERSION}"
    sha256="${PINNED_SHA256}"
    if ((local_images)); then
        image_exists "${PREVIOUS_IMAGE}" || die "${EXIT_ROLLBACK_FAILED}" "no previous image (${PREVIOUS_IMAGE}) found"
        prev_pin="$(image_pin "${PREVIOUS_IMAGE}")" \
            || die "${EXIT_ROLLBACK_FAILED}" "cannot determine the signal-cli version of ${PREVIOUS_IMAGE}"
    else
        image="$(configured_image)"
        prev_pin="${PINNED_VERSION} ${PINNED_SHA256}"
        if image_exists "${image}" && pin="$(image_pin "${image}" 2>/dev/null)"; then
            prev_pin="${pin}"
            version="${pin% *}"
            sha256="${pin#* }"
        fi
    fi
    prev_version="${prev_pin% *}"
    if [[ -f "${data_dir}/signal-cli.version" ]]; then
        backup_version="$(sed -n 's/^SIGNAL_CLI_VERSION=\(.*\)$/\1/p' "${data_dir}/signal-cli.version")"
        if [[ "${backup_version}" != "${prev_version}" ]]; then
            log "WARNING: backup was taken with signal-cli ${backup_version}, the restored data will run with ${prev_version}"
        fi
    fi

    if ((local_images)); then
        log "rolling back to the previous signal-cli image AND restoring data from ${data_dir}"
    else
        log "restoring data from ${data_dir} (published images: the image stays ${image})"
    fi
    if [[ -n "${services}" ]]; then
        compose stop || die "${EXIT_ROLLBACK_FAILED}" "stopping services failed"
    fi
    log "backing up the current data before restoring"
    backup_volumes "-pre-rollback" "${version}" "${sha256}" \
        || die "${EXIT_ROLLBACK_FAILED}" "safety backup failed, nothing restored"
    restore_volumes "${data_dir}"
    if ((local_images)); then
        pin_previous_image || die "${EXIT_ROLLBACK_FAILED}" "restoring the previous image failed"
    fi
    if [[ -z "${services}" ]]; then
        log "the stack was not running; leaving it stopped"
    else
        start_services "${services}" || die "${EXIT_ROLLBACK_FAILED}" "starting services failed"
        wait_healthy "${services}" || die "${EXIT_ROLLBACK_FAILED}" "the Signal side is not healthy after the rollback"
    fi
    if ((local_images)); then
        log "rollback with data succeeded, now on signal-cli $(pinned SIGNAL_CLI_VERSION)"
    else
        log "data restore succeeded, running signal-cli ${prev_version}"
    fi
}

cmd_backup() {
    local services backup_dir keep="" rc=0 pin version sha256 image
    while (($#)); do
        case "$1" in
            --keep)
                [[ $# -ge 2 ]] || die "${EXIT_USAGE}" "--keep needs a number"
                keep="$2"
                shift
                ;;
            -h | --help) usage; exit 0 ;;
            *) usage; die "${EXIT_USAGE}" "unknown argument: $1" ;;
        esac
        shift
    done
    if [[ -n "${keep}" ]]; then
        valid_keep "${keep}" || die "${EXIT_USAGE}" "--keep needs a positive number, got: ${keep}"
    fi
    require_tools docker tar
    acquire_lock
    read_pinned
    detect_bridge_tag
    version="${PINNED_VERSION}"
    sha256="${PINNED_SHA256}"
    # Version of the configured image (local or published), if present
    image="$(configured_image)"
    if image_exists "${image}" && pin="$(image_pin "${image}" 2>/dev/null)"; then
        version="${pin% *}"
        sha256="${pin#* }"
    fi
    services="$(running_services)"
    if [[ -n "${services}" ]]; then
        log "stopping services for the backup"
        compose stop || die "${EXIT_ERROR}" "stopping services failed"
    fi
    # On INT/TERM: the EXIT trap removes the incomplete dir; restart what
    # was stopped
    trap 'on_backup_interrupt 130 "${services}"' INT
    trap 'on_backup_interrupt 143 "${services}"' TERM
    if backup_volumes "" "${version}" "${sha256}"; then
        backup_dir="${BACKUP_RESULT}"
    else
        rc="${EXIT_BACKUP}"
    fi
    default_traps
    if [[ -n "${services}" ]]; then
        log "starting services again"
        start_services "${services}" || rc="${EXIT_ERROR}"
    fi
    if ((rc != 0)); then
        die "${rc}" "backup failed"
    fi
    if [[ -n "${keep}" ]]; then
        prune_backups "${keep}"
    fi
    printf '%s\n' "${backup_dir}"
}

on_backup_interrupt() {
    local rc="$1" services="$2"
    if [[ "${BASHPID}" != "${MAIN_PID}" ]]; then
        exit "${rc}"
    fi
    default_traps
    log "backup interrupted"
    start_services "${services}" || log "WARNING: restarting the services failed"
    exit "${rc}"
}

cmd_prune_backups() {
    local keep="${BACKUP_KEEP}"
    while (($#)); do
        case "$1" in
            --keep)
                [[ $# -ge 2 ]] || die "${EXIT_USAGE}" "--keep needs a number"
                keep="$2"
                shift
                ;;
            -h | --help) usage; exit 0 ;;
            *) usage; die "${EXIT_USAGE}" "unknown argument: $1" ;;
        esac
        shift
    done
    valid_keep "${keep}" || die "${EXIT_USAGE}" "--keep needs a positive number, got: ${keep}"
    acquire_lock
    prune_backups "${keep}"
}

cmd_status() {
    local latest prev_version cur_pin service status rc=0 running configured
    [[ $# -eq 0 ]] || { usage; die "${EXIT_USAGE}" "status takes no arguments"; }
    require_tools docker
    read_pinned
    detect_bridge_tag
    make_work_dir
    configured="$(configured_image)"
    printf 'pinned signal-cli:   %s\n' "${PINNED_VERSION}"
    printf 'pinned sha256:       %s\n' "${PINNED_SHA256}"
    if [[ "${configured}" != "${CURRENT_IMAGE}" ]]; then
        # Published images (or unknown): no local current/previous images
        if image_exists "${configured}"; then
            cur_pin="$(image_pin "${configured}" 2>/dev/null || echo unknown)"
            printf 'configured image:    %s (signal-cli %s)\n' "${configured}" "${cur_pin% *}"
        else
            printf 'configured image:    %s (not pulled)\n' "${configured:-unknown}"
        fi
    elif image_exists "${CURRENT_IMAGE}"; then
        cur_pin="$(image_pin "${CURRENT_IMAGE}" 2>/dev/null || echo unknown)"
        printf 'current image:       %s (signal-cli %s)\n' "${CURRENT_IMAGE}" "${cur_pin% *}"
        if [[ "${cur_pin}" != "${PINNED_VERSION} ${PINNED_SHA256}" ]]; then
            printf 'WARNING:             current image does not match the pin (deploy with: just signal-upgrade --pinned)\n'
        fi
    else
        printf 'current image:       %s (not built)\n' "${CURRENT_IMAGE}"
    fi
    if [[ "${configured}" == "${CURRENT_IMAGE}" ]]; then
        if image_exists "${PREVIOUS_IMAGE}"; then
            prev_version="$(image_pin "${PREVIOUS_IMAGE}" 2>/dev/null || echo unknown)"
            printf 'previous image:      %s (signal-cli %s)\n' "${PREVIOUS_IMAGE}" "${prev_version% *}"
        else
            printf 'previous image:      none\n'
        fi
    fi
    if command -v curl >/dev/null 2>&1 && latest="$(latest_release 2>/dev/null)"; then
        printf 'latest release:      %s\n' "${latest}"
    else
        printf 'latest release:      unknown (GitHub not reachable)\n'
    fi
    running="$(running_services)"
    for service in signal-cli bridge; do
        status="$(container_health "${service}")"
        printf 'service %-12s %s\n' "${service}:" "${status}"
        if has_service "${running}" "${service}" && [[ "${status}" != healthy ]]; then
            rc="${EXIT_UNHEALTHY}"
        fi
    done
    printf 'recent backups:\n'
    if [[ -d "${BACKUP_ROOT}" ]]; then
        find "${BACKUP_ROOT}" -mindepth 1 -maxdepth 1 -type d -printf '  %f\n' | sort | tail -n 5
    fi
    return "${rc}"
}

main() {
    local command="${1:-}"
    [[ $# -gt 0 ]] && shift
    check_settings
    case "${command}" in
        upgrade) cmd_upgrade "$@" ;;
        rollback) cmd_rollback "$@" ;;
        backup) cmd_backup "$@" ;;
        prune-backups) cmd_prune_backups "$@" ;;
        status) cmd_status "$@" ;;
        -h | --help | help) usage ;;
        "") usage; exit "${EXIT_USAGE}" ;;
        *) usage; die "${EXIT_USAGE}" "unknown command: ${command}" ;;
    esac
}

main "$@"
