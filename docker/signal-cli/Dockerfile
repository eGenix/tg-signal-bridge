# signal-cli JSON-RPC daemon image.
#
# The version and checksum are pinned in signal-cli.version (single source),
# which this build reads itself, so a plain `docker compose build` works.
#
# The SIGNAL_CLI_VERSION / SIGNAL_CLI_SHA256 build args are optional. When
# set (the justfile, the upgrade script and CI pass them from the version
# file), they have to match the version file and are recorded as image
# labels. The pinned values are always available inside the image in
# /opt/signal-cli/signal-cli.version.
#
# signal-cli 0.14.x requires Java 25. The base image is pinned by digest;
# Dependabot updates the digest.

FROM eclipse-temurin:25-jre-resolute@sha256:1e7c7628a7039379d9c207e91f9532e13cfae43482c2f5c82b6efc901a0d853f AS jre

# --- Download and verify the release tarball ---------------------------------
FROM jre AS download

SHELL ["/bin/bash", "-o", "pipefail", "-c"]

# curl to download, zip/unzip/binutils to slim down the native libs (this
# stage only)
RUN set -eu; \
    apt-get update; \
    apt-get install -y --no-install-recommends binutils ca-certificates curl unzip zip; \
    rm -rf /var/lib/apt/lists/*

ARG SIGNAL_CLI_VERSION=""
ARG SIGNAL_CLI_SHA256=""

COPY signal-cli.version /tmp/signal-cli.version

RUN set -eu; \
    version="$(sed -n 's/^SIGNAL_CLI_VERSION=\([0-9]\{1,\}\.[0-9]\{1,\}\.[0-9]\{1,\}\)$/\1/p' /tmp/signal-cli.version)"; \
    sha256="$(sed -n 's/^SIGNAL_CLI_SHA256=\([0-9a-f]\{64\}\)$/\1/p' /tmp/signal-cli.version)"; \
    if [ -z "${version}" ] || [ -z "${sha256}" ]; then \
        echo "invalid or missing SIGNAL_CLI_VERSION / SIGNAL_CLI_SHA256 in signal-cli.version" >&2; exit 1; \
    fi; \
    if { [ -n "${SIGNAL_CLI_VERSION}" ] && [ "${SIGNAL_CLI_VERSION}" != "${version}" ]; } \
        || { [ -n "${SIGNAL_CLI_SHA256}" ] && [ "${SIGNAL_CLI_SHA256}" != "${sha256}" ]; }; then \
        echo "build args do not match signal-cli.version (${version} ${sha256})" >&2; exit 1; \
    fi; \
    curl -fsSL --proto '=https' --retry 3 -o /tmp/signal-cli.tar.gz \
        "https://github.com/AsamK/signal-cli/releases/download/v${version}/signal-cli-${version}.tar.gz"; \
    echo "${sha256}  /tmp/signal-cli.tar.gz" | sha256sum -c -; \
    mkdir -p /opt; \
    tar -xzf /tmp/signal-cli.tar.gz --no-same-owner -C /opt; \
    mv "/opt/signal-cli-${version}" /opt/signal-cli; \
    printf 'SIGNAL_CLI_VERSION=%s\nSIGNAL_CLI_SHA256=%s\n' "${version}" "${sha256}" \
        > /opt/signal-cli/signal-cli.version; \
    install -d /opt/signal-cli/native; \
    # libsignal and sqlite-jdbc bundle native libs for all platforms in their \
    # jars and extract them to java.io.tmpdir at runtime, which fails on the \
    # noexec /tmp (and libsignal's is ~200 MB unstripped). Install only the \
    # stripped Linux x86_64 libs on a fixed path and drop the bundled ones. \
    jar="$(echo /opt/signal-cli/lib/libsignal-client-*.jar)"; \
    test -f "${jar}"; \
    unzip -q -p "${jar}" libsignal_jni_amd64.so > /tmp/libsignal_jni.so; \
    strip --strip-debug -o /opt/signal-cli/native/libsignal_jni.so /tmp/libsignal_jni.so; \
    zip -q -d "${jar}" 'libsignal_jni*' 'signal_jni*'; \
    jar="$(echo /opt/signal-cli/lib/sqlite-jdbc-*.jar)"; \
    test -f "${jar}"; \
    unzip -q -p "${jar}" org/sqlite/native/Linux/x86_64/libsqlitejdbc.so \
        > /opt/signal-cli/native/libsqlitejdbc.so; \
    test -s /opt/signal-cli/native/libsqlitejdbc.so; \
    zip -q -d "${jar}" 'org/sqlite/native/*'; \
    chmod 0644 /opt/signal-cli/native/*.so; \
    rm -f /tmp/signal-cli.tar.gz /tmp/libsignal_jni.so

# --- Runtime image ------------------------------------------------------------
FROM jre

ARG SIGNAL_CLI_VERSION=""
ARG SIGNAL_CLI_SHA256=""

LABEL org.opencontainers.image.title="tg-signal-bridge signal-cli" \
      org.opencontainers.image.description="signal-cli JSON-RPC daemon for tg-signal-bridge" \
      org.opencontainers.image.version="${SIGNAL_CLI_VERSION}" \
      org.opencontainers.image.licenses="GPL-3.0-only" \
      org.opencontainers.image.source="https://github.com/AsamK/signal-cli" \
      tg-signal-bridge.signal-cli.version="${SIGNAL_CLI_VERSION}" \
      tg-signal-bridge.signal-cli.sha256="${SIGNAL_CLI_SHA256}"

RUN set -eu; \
    groupadd --system --gid 10001 signal; \
    useradd --system --uid 10001 --gid signal --no-create-home \
        --home-dir /var/lib/signal-cli --shell /usr/sbin/nologin signal; \
    install -d -m 0700 -o signal -g signal /var/lib/signal-cli /var/lib/signal-cli/attachments

COPY --from=download /opt/signal-cli /opt/signal-cli
COPY --chmod=0755 healthcheck.sh /usr/local/bin/signal-cli-healthcheck
COPY --chmod=0755 entrypoint.sh /usr/local/bin/signal-cli-entrypoint

ENV PATH="/opt/signal-cli/bin:${PATH}" \
    MALLOC_ARENA_MAX=2 \
    JAVA_OPTS="-Xms32m -Xmx256m -XX:MaxMetaspaceSize=128m -XX:ReservedCodeCacheSize=64m -XX:+UseSerialGC -XX:+ExitOnOutOfMemoryError -Djava.io.tmpdir=/tmp -Djava.library.path=/opt/signal-cli/native -Dorg.sqlite.lib.path=/opt/signal-cli/native -Dorg.sqlite.lib.name=libsqlitejdbc.so"

USER 10001:10001
WORKDIR /var/lib/signal-cli
VOLUME ["/var/lib/signal-cli"]
EXPOSE 7583

HEALTHCHECK --interval=30s --timeout=10s --start-period=60s --retries=3 \
    CMD ["signal-cli-healthcheck"]

# Runs signal-cli in multi-account JSON-RPC daemon mode (manual receive mode)
# plus a background cleaner for received attachments, see entrypoint.sh
ENTRYPOINT ["signal-cli-entrypoint"]
