# The schema uses SQLite's unhex and ordered aggregate arguments.
FROM docker.io/library/python:3.12-slim-trixie AS base

FROM base AS builder
RUN python -m pip install --no-cache-dir --timeout 30 --retries 2 uv==0.13.7
ENV UV_PYTHON_DOWNLOADS=never \
    UV_PROJECT_ENVIRONMENT=/opt/venv \
    UV_LINK_MODE=copy \
    UV_HTTP_TIMEOUT=30 \
    UV_HTTP_RETRIES=2 \
    PIP_DEFAULT_TIMEOUT=30 \
    PIP_RETRIES=2
WORKDIR /build
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --group build --no-install-project
COPY src/ ./src/
COPY README.md LICENSE ./
# Git metadata never enters the build context. Release CI passes the tag's version;
# an ordinary local build remains a development build without release update notices.
ARG VERSION=0.0.0.dev0
RUN SETUPTOOLS_SCM_PRETEND_VERSION="$VERSION" uv build --wheel --no-build-isolation --python /opt/venv/bin/python --out-dir /wheels \
    && uv sync --frozen --no-dev --no-install-project \
    && uv pip install --python /opt/venv/bin/python --no-deps /wheels/*.whl

FROM base AS runtime
LABEL org.opencontainers.image.title="TuneConsole" \
      org.opencontainers.image.description="Local YouTube Music library management and recommendations" \
      org.opencontainers.image.source="https://github.com/reubenfirmin/TuneConsole" \
      org.opencontainers.image.licenses="MIT"
RUN groupadd --gid 10001 tuneconsole \
    && useradd --uid 10001 --gid tuneconsole --create-home tuneconsole \
    && install -d -o tuneconsole -g tuneconsole /data
RUN apt-get update \
    && apt-get install -y --no-install-recommends 'ffmpeg=7:7.1.*' \
    && rm -rf /var/lib/apt/lists/*
COPY --from=builder /opt/venv /opt/venv
ENV PATH="/opt/venv/bin:$PATH" \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    YT_PLAYLIST_HOME=/data \
    YT_PLAYLIST_CONTAINER=1 \
    PORT=8765
USER 10001:10001
WORKDIR /data
EXPOSE 8765
HEALTHCHECK --interval=30s --timeout=5s --start-period=30s --retries=3 \
    CMD ["python", "-c", "import os, pathlib, urllib.request; args = pathlib.Path('/proc/1/cmdline').read_text().split('\\0'); port = next((a.split('=', 1)[1] if a.startswith('--port=') else args[i + 1] for i, a in enumerate(args) if a.startswith('--port=') or (a == '--port' and i + 1 < len(args))), os.environ.get('PORT', '8765')); urllib.request.urlopen(f'http://127.0.0.1:{port}/bridge/status', timeout=3).read()"]
ENTRYPOINT ["yt-playlist"]
CMD ["--host", "0.0.0.0", "--port", "8765"]
