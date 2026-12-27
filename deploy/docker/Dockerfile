FROM python:3.12-slim AS builder
ENV PIP_DISABLE_PIP_VERSION_CHECK=1
WORKDIR /build
COPY apps/server/pyproject.toml apps/server/README.md apps/server/LICENSE apps/server/NOTICE apps/server/MANIFEST.in apps/server/requirements.txt apps/server/setup.cfg ./
COPY apps/server/src/ ./src/
RUN python -m pip wheel --no-cache-dir --wheel-dir /wheels .

FROM python:3.12-slim
ARG VOD_VERSION=4.0.0
ARG VCS_REF=unknown
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    MALLOC_ARENA_MAX=2 \
    VOD_HOST=0.0.0.0 \
    VOD_PORT=8099 \
    VOD_BASE_DIR=/data
RUN groupadd --system --gid 10001 vod \
    && useradd --system --uid 10001 --gid vod --home-dir /data vod \
    && mkdir -p /data /app \
    && chown 10001:10001 /data /app
COPY --from=builder /wheels /wheels
RUN python -m pip install --no-cache-dir --no-index --find-links=/wheels quark-vod \
    && test "$(python -c 'from quark_vod import __version__; print(__version__)')" = "$VOD_VERSION" \
    && rm -rf /wheels
WORKDIR /app
USER 10001:10001
EXPOSE 8099
LABEL org.opencontainers.image.title="Quark-VOD" \
      org.opencontainers.image.description="Portable Quark on-demand playback service" \
      org.opencontainers.image.version="$VOD_VERSION" \
      org.opencontainers.image.revision="$VCS_REF" \
      org.opencontainers.image.source="https://github.com/gnod-x/quark-vod" \
      org.opencontainers.image.licenses="MIT"
ENTRYPOINT ["quark-vod"]
