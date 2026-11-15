# tg-signal-bridge image. Build context: the project root.
#
#   docker compose build bridge

# Base images are pinned by digest; Dependabot updates the digests.
FROM ghcr.io/astral-sh/uv:0.13@sha256:5cc1805e2426484abca4ad46ea783bab281fdb225fd82d8ce6d66a81254bac85 AS uv
FROM python:3.14-slim@sha256:9aaa474097d094040649f2162a627c0049b408f52138d980916788d80f04802f AS python

# --- Build the virtual environment --------------------------------------------
FROM python AS build

COPY --from=uv /uv /usr/local/bin/uv

ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    UV_PYTHON=/usr/local/bin/python3 \
    UV_PROJECT_ENVIRONMENT=/app/.venv

WORKDIR /src

# Dependencies first: this layer only changes when the lock file changes
RUN --mount=type=cache,target=/root/.cache/uv \
    --mount=type=bind,source=pyproject.toml,target=pyproject.toml \
    --mount=type=bind,source=uv.lock,target=uv.lock \
    uv sync --frozen --no-dev --no-install-project

# Then the project itself (installed non-editable, so /src is not needed later)
COPY pyproject.toml uv.lock README.md LICENSE.md ./
COPY src ./src
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev --no-editable

# --- Runtime image ------------------------------------------------------------
FROM python

LABEL org.opencontainers.image.title="tg-signal-bridge" \
      org.opencontainers.image.description="Bridge between Telegram groups and Signal groups" \
      org.opencontainers.image.licenses="Apache-2.0" \
      org.opencontainers.image.vendor="eGenix.com Software, Skills and Services GmbH" \
      org.opencontainers.image.source="https://github.com/egenix/tg-signal-bridge"

RUN set -eu; \
    groupadd --system --gid 10001 bridge; \
    useradd --system --uid 10001 --gid bridge --no-create-home \
        --home-dir /data --shell /usr/sbin/nologin bridge; \
    install -d -m 0700 -o bridge -g bridge /config /data

COPY --from=build /app/.venv /app/.venv

ENV PATH="/app/.venv/bin:${PATH}" \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    TGSB_CONFIG=/config/bridge.toml \
    PTB_TIMEDELTA=1 \
    HOME=/data

USER 10001:10001
WORKDIR /data
VOLUME ["/config", "/data"]

HEALTHCHECK --interval=30s --timeout=15s --start-period=30s --retries=3 \
    CMD ["tgsb", "health", "--quick"]

ENTRYPOINT ["tgsb"]
CMD ["run"]
