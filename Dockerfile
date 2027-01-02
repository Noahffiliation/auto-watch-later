FROM cgr.dev/chainguard/wolfi-base@sha256:b21adfae7b9dbb0d111b082ad484b38ec007d86b3bdc5b67b2bdeafbeebb82d1 AS builder

RUN apk add --no-cache python-3.15-base uv && \
    mkdir -p /rootfs/tmp /rootfs/home/appuser /rootfs/app /rootfs/data && \
    apk add --no-cache --initdb --no-scripts \
      --root=/rootfs \
      --keys-dir=/etc/apk/keys \
      --repositories-file=/etc/apk/repositories \
      ca-certificates-bundle \
      python-3.15-base \
      wolfi-baselayout && \
    printf 'root:x:0:0:root:/root:/sbin/nologin\nappuser:x:1000:1000:appuser:/home/appuser:/sbin/nologin\n' > /rootfs/etc/passwd && \
    printf 'root:x:0:\nappuser:x:1000:\n' > /rootfs/etc/group && \
    chown -R 1000:1000 /rootfs/home/appuser /rootfs/data /rootfs/tmp && \
    chmod 700 /rootfs/tmp && \
    rm -rf /rootfs/etc/shadow /rootfs/etc/apk /rootfs/var/cache/apk

WORKDIR /app
COPY pyproject.toml uv.lock ./
ENV UV_PYTHON=/usr/bin/python3.15 \
    UV_PYTHON_DOWNLOADS=never \
    UV_LINK_MODE=copy
RUN uv sync --no-build --locked --no-dev --no-install-project

FROM scratch

COPY --from=builder /rootfs /
COPY --from=builder /app/.venv /app/.venv
COPY auto_watch_later.py /app/auto_watch_later.py

ENV DATA_DIR=/data \
    HOME=/home/appuser \
    PATH="/app/.venv/bin:/usr/bin" \
    PYTHONUNBUFFERED=1

WORKDIR /data
USER appuser

CMD ["python", "/app/auto_watch_later.py"]
