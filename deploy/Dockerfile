# Decision Ledger server image (self-hosted or hosted edition).
# Build from the repository root:  docker build -f deploy/Dockerfile -t decision-ledger .
FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    DL_EDITION=selfhost \
    DL_DB=/data/ledger.sqlite3 \
    DL_BACKUP_DIR=/data/backups \
    DL_HOST=0.0.0.0 \
    DL_PORT=8765

RUN useradd --system --uid 10001 --home-dir /data --shell /usr/sbin/nologin ledger \
    && mkdir -p /data && chown ledger:ledger /data

WORKDIR /app
COPY pyproject.toml README.md /app/
COPY decision_ledger /app/decision_ledger
RUN pip install --no-cache-dir "/app[server]" && rm -rf /root/.cache

USER ledger
VOLUME ["/data"]
EXPOSE 8765
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
  CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8765/healthz', timeout=4).status == 200 else 1)"

CMD ["decision-ledger", "serve"]
