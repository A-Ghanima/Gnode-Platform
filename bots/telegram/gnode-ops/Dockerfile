# syntax=docker/dockerfile:1
# Base image digest-pinned (resolved from Docker Hub 2026-12-09); bump tag+digest together.
FROM python:3.12-alpine3.22@sha256:a190708a2dec1bd18b1decb539f8e8f5407abaa9bf39cacda583f7f8c11db322 AS deps
ENV PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1
COPY requirements.txt .
RUN pip install --prefix=/install -r requirements.txt

FROM python:3.12-alpine3.22@sha256:a190708a2dec1bd18b1decb539f8e8f5407abaa9bf39cacda583f7f8c11db322
# apk packages are not version-pinned (Alpine repos drop old versions); the base image digest above is the pin.
# docker-cli + compose plugin: the update engine runs fixed-argv `docker`/`docker compose` commands (no shell).
# mariadb-client / postgresql-client / sqlite: the dump tools the backup engine calls.
RUN apk add --no-cache docker-cli docker-cli-compose mariadb-client postgresql-client sqlite tzdata \
 && addgroup -S -g 10001 gnode && adduser -S -u 10001 -G gnode -h /home/gnode gnode \
 && mkdir -p /data /backups /home/gnode/.docker && chown -R gnode:gnode /data /backups /home/gnode
COPY --from=deps /install /usr/local
WORKDIR /app
# --chmod: source modes must never make code unreadable to uid 10001
COPY --chmod=755 app ./app
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 DATA_DIR=/data BACKUP_ROOT=/backups HOME=/home/gnode
USER gnode
HEALTHCHECK --interval=60s --timeout=5s --start-period=60s --retries=3 \
  CMD python -c "import os,sys,time; sys.exit(0 if time.time()-os.path.getmtime('/data/heartbeat')<120 else 1)"
ENTRYPOINT ["python", "-m", "app.main"]
