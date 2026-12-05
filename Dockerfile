FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

# Debian security fixes published since the base image was built.
RUN apt-get update \
    && apt-get upgrade -y --no-install-recommends \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt .
RUN pip install -r requirements.txt

COPY partage_forwarder/ ./partage_forwarder/

# Run unprivileged: the process parses mail from anyone. uid 1000 is the
# first user on most Linux hosts (a Raspberry Pi included), so ./data stays
# writable from both sides of the bind mount.
RUN useradd --uid 1000 --user-group --no-create-home --home-dir /nonexistent \
        --shell /usr/sbin/nologin forwarder
USER forwarder

VOLUME ["/data"]

HEALTHCHECK --interval=5m --timeout=10s --start-period=2m \
    CMD ["python", "-m", "partage_forwarder", "--healthcheck"]

CMD ["python", "-m", "partage_forwarder"]
