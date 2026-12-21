# kalki-api — control gateway. Mem cap 480m is enforced in compose/, not here.
# Build context is kalki-os/api/ ; nothing outside it is copied, so the image
# cannot accidentally carry worker or db sources into the request path.
FROM python:3.12-slim-bookworm AS runtime

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

# curl only for the compose healthcheck; no compilers, no package managers left behind.
RUN apt-get update \
 && apt-get install -y --no-install-recommends curl \
 && rm -rf /var/lib/apt/lists/* \
 && useradd --system --create-home --uid 10001 --shell /usr/sbin/nologin kalki

WORKDIR /srv/kalki

COPY requirements.txt ./
RUN pip install --no-deps -r requirements.txt

COPY app ./app

# The PIN geocoder and the breach-prefix file are data, not code: they are
# mounted read-only at runtime (KALKI_PIN_DB / KALKI_PWNED_FILE). Baking the
# 19k-row SQLite in would make every image pull 40 MB for a file that changes
# once a quarter.
RUN mkdir -p /var/lib/kalki/geo && chown -R kalki:kalki /var/lib/kalki /srv/kalki

USER kalki
EXPOSE 8080

# One worker: the tenant pool cache, the rate-limit L1 and the SSE fan-out are
# per-process state. Scaling means moving those to Redis first, not adding workers.
HEALTHCHECK --interval=30s --timeout=4s --start-period=20s --retries=3 \
  CMD curl -fsS http://127.0.0.1:8080/api/v1/ops/health || exit 1

CMD ["uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", "8080", "--workers", "1", "--limit-concurrency", "64", "--backlog", "128", "--timeout-keep-alive", "5", "--h11-max-incomplete-event-size", "16384"]
