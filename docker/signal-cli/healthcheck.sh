#!/bin/bash
# Container health check for the signal-cli JSON-RPC daemon.
#
# Checks:
# - the attachment cleaner started by the entrypoint is alive
# - JSON-RPC "version" and "listAccounts" requests to the daemon's TCP
#   socket return a result within the timeout
# - once an account is registered (accounts.json lists an account with a
#   UUID), listAccounts must not return an empty list, i.e. signal-cli
#   could load the account data
# Uses bash's /dev/tcp, so no extra tools are needed in the image.
set -euo pipefail

host="${SIGNAL_CLI_RPC_HOST:-127.0.0.1}"
port="${SIGNAL_CLI_RPC_PORT:-7583}"
timeout="${SIGNAL_CLI_HEALTH_TIMEOUT:-5}"
accounts_file=/var/lib/signal-cli/data/accounts.json
cleaner_pid_file=/tmp/attachment-cleaner.pid

# The cleaner's parent is the JVM (exec'd by the entrypoint), which does not
# reap children: a dead cleaner stays a zombie, so check the process state
cleaner_pid="$(cat "${cleaner_pid_file}" 2>/dev/null || true)"
cleaner_state=""
if [[ "${cleaner_pid}" =~ ^[0-9]+$ && -r "/proc/${cleaner_pid}/stat" ]]; then
    cleaner_state="$(sed 's/^.*) //' "/proc/${cleaner_pid}/stat" | cut -d ' ' -f 1)"
fi
if [[ -z "${cleaner_state}" || "${cleaner_state}" == [ZX] ]]; then
    printf 'signal-cli health check: attachment cleaner is not running\n' >&2
    exit 1
fi

exec 3<>"/dev/tcp/${host}/${port}"

# Send a request, store the response line in RESPONSE
request() {
    local method="$1" id="health-$1" line
    printf '{"jsonrpc":"2.0","method":"%s","id":"%s"}\n' "${method}" "${id}" >&3
    # Skip notifications which may arrive before the response
    while IFS= read -r -t "${timeout}" line <&3; do
        if [[ "${line}" == *"\"id\":\"${id}\""* ]]; then
            if [[ "${line}" == *'"result"'* ]]; then
                RESPONSE="${line}"
                return 0
            fi
            printf 'signal-cli health check: %s failed: %s\n' "${method}" "${line}" >&2
            return 1
        fi
    done
    printf 'signal-cli health check: no response to %s within %ss\n' "${method}" "${timeout}" >&2
    return 1
}

RESPONSE=""
request version
request listAccounts
if [[ "${RESPONSE}" == *'"result":[]'* ]] && [[ -f "${accounts_file}" ]] \
    && grep -q -E '"uuid" *: *"[0-9a-fA-F-]+"' "${accounts_file}"; then
    printf 'signal-cli health check: an account is registered, but listAccounts is empty\n' >&2
    exit 1
fi
