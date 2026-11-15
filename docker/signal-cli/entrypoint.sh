#!/bin/sh
# Entrypoint for the signal-cli container.
#
# signal-cli stores every received attachment in its attachments dir and
# never deletes it. The bridge fetches attachments right after receiving a
# message, so a background loop deletes attachment files older than
# SIGNAL_CLI_ATTACHMENT_MAX_AGE minutes (default 15, minimum 5) every
# SIGNAL_CLI_ATTACHMENT_CLEAN_INTERVAL seconds (default 300). Trade-off: an
# attachment the bridge has not fetched within that time (worst case: max age
# plus interval, i.e. 20 minutes by default) is lost.
#
# The daemon runs in multi-account mode (no -a), so registration works via
# JSON-RPC as well, and in manual receive mode, so messages stay queued on
# the Signal server until the bridge subscribes.
set -eu

config_dir=/var/lib/signal-cli
attachments_dir="${config_dir}/attachments"
max_age="${SIGNAL_CLI_ATTACHMENT_MAX_AGE:-15}"
interval="${SIGNAL_CLI_ATTACHMENT_CLEAN_INTERVAL:-300}"

case "${max_age}" in
    '' | *[!0-9]*) echo "invalid SIGNAL_CLI_ATTACHMENT_MAX_AGE: ${max_age}" >&2; exit 1 ;;
esac
if [ "${max_age}" -lt 5 ]; then
    echo "SIGNAL_CLI_ATTACHMENT_MAX_AGE must be at least 5 (minutes): ${max_age}" >&2
    exit 1
fi
case "${interval}" in
    '' | *[!0-9]* | 0) echo "invalid SIGNAL_CLI_ATTACHMENT_CLEAN_INTERVAL: ${interval}" >&2; exit 1 ;;
esac

clean_attachments() {
    while :; do
        if [ -d "${attachments_dir}" ]; then
            find "${attachments_dir}" -xdev -mindepth 1 -type f -mmin "+${max_age}" -delete \
                || echo "signal-cli-entrypoint: cleaning ${attachments_dir} failed" >&2
        fi
        sleep "${interval}"
    done
}

clean_attachments &
# The health check verifies that the cleaner is still alive
echo "$!" > /tmp/attachment-cleaner.pid

exec signal-cli --config "${config_dir}" daemon --tcp 0.0.0.0:7583 \
    --receive-mode manual "$@"
