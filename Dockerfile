FROM python:3.15-slim

ARG GRID_UID=1000
ARG GRID_GID=1000
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    SEARXNG_URL=http://searxng:8080

RUN apt-get update \
    && apt-get install --no-install-recommends -y ca-certificates curl ffmpeg git procps fonts-dejavu-core \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd --gid "${GRID_GID}" grid \
    && useradd --create-home --uid "${GRID_UID}" --gid "${GRID_GID}" --shell /bin/bash grid

# Nothing external is installed here to be depended on later: the code index
# (core.codeindex), the tracker (core.tracker) and the browser node
# (grid_node_go) are part of the product. ffmpeg stays because the Telegram
# voice channel and core.speech_processor encode Ogg/Opus with it, and no
# Python library in the image does that on its own.
RUN command -v ffmpeg \
    && command -v ffprobe

WORKDIR /app
COPY . /app
# /data is where the accounts server keeps its state (CMD below); it belongs to
# the unprivileged user the server runs as. A mounted volume or host directory
# over it must be writable by that uid 1000 (docs/en/deployment.md#docker).
RUN --mount=type=cache,target=/root/.cache/pip python -m pip install . \
    && mkdir -p /config /data /workspace \
    && chown -R grid:grid /config /data /workspace

USER grid
WORKDIR /workspace

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/', timeout=3)"

# Secure by default: a site where users sign in, each with a space of their own,
# and no implicit admin for whoever reaches the port open by `docker run -p`.
# Every connection must authenticate, so listening on all interfaces is what a
# published port is for. With --accounts every user's agents run in a container
# of their own, which needs a Docker backend: without one the server refuses to
# start (fail closed) instead of running commands on this machine. The image
# never mounts a Docker socket by itself - reaching a daemon is a deployment
# decision with its own risks (docs/en/deployment.md#network-and-isolation).
#
# For one local user with no sign-in, pass --unsafe-single-user explicitly and
# publish the port on loopback only; see docs/en/deployment.md#docker.
CMD ["grid-web-chat", "--accounts", "--data-dir", "/data", "--routing", "/app/routing.yaml", "--host", "0.0.0.0", "--port", "8000"]
