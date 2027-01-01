# The sandbox image: one container per user of a server with accounts
# (core.managers.container_manager, isolation.image - grid-agent:latest by default).
#
# The server stays on the host; only the agents' commands run here: shell
# commands and git through `docker exec`. The user's workspace is bind-mounted
# at /workspace. Nothing of Grid itself is in the image, so the build context is
# this directory alone:
#
#   docker build -t grid-agent:latest docker/agent
#
# Nothing else is installed on purpose. The tracker and the code index are part
# of GRID and run in the server's own process, so the sandbox needs no task
# database, no index binary and no runtime to carry them: a project opened on a
# laptop, a phone or a server sees the same tools. The server image (the
# Dockerfile at the repository root) is a different image.

FROM python:3.15-slim

# The user the container manager runs and execs as. 1000 matches the usual
# first user of a Linux host, so files the agents create in a bind-mounted
# workspace belong to that user there.
ARG AGENT_UID=1000
ARG AGENT_GID=1000

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

RUN apt-get update \
    && apt-get install --no-install-recommends -y ca-certificates curl git procps ripgrep \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd --gid "${AGENT_GID}" agent \
    && useradd --create-home --uid "${AGENT_UID}" --gid "${AGENT_GID}" --shell /bin/bash agent

RUN command -v rg \
    && command -v git \
    && mkdir -p /workspace \
    && chown agent:agent /workspace

USER agent
WORKDIR /workspace

# The container only waits: every command comes through `docker exec`.
CMD ["sleep", "infinity"]
