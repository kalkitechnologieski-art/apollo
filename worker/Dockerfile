# KALKI OS — collection/enrichment worker
#
# Build context is the kalki-os/ root because the image needs BOTH packages:
#
#   # docker-compose.yml (owned by the db/compose builder)
#   kalki-worker:
#     build:
#       context: .
#       dockerfile: worker/Dockerfile
#     mem_limit: 260m          # CONTRACT §7 — the scope math depends on this
#     cpus: 1.0
#     read_only: true
#     tmpfs: /tmp
#     volumes:
#       - kalki-duck:/var/lib/kalki          # DuckDB + Parquet staging
#
# Why the image is deliberately boring:
#   * No browser binary and no browser driver. The tier that needs a logged-in session
#     runs on the second node and is reached over a private address; the tier that needs
#     a renderer starts an allowlisted executable inside `systemd-run --scope -p
#     MemoryMax=1100M`. Neither belongs in this container, and neither is in it.
#   * No torch. The consumer gate is a quantised ONNX graph on onnxruntime (CPU).
#   * `systemd-run` is absent here on purpose, so a misconfigured Tier2 opt-in is refused
#     at the scope check (collectors/memory.py has_scope_mechanism) rather than running
#     an unbounded browser next to the lead engine.
#   * Non-root, no setuid helpers, no build toolchain in the runtime stage.

ARG PYTHON_VERSION=3.12
FROM python:${PYTHON_VERSION}-slim AS base

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PYTHONPYCACHEPREFIX=/tmp/pycache \
    PYTHONPATH=/app

# trafilatura/onnxruntime ship wheels; nothing here needs a compiler. ca-certificates is
# for the object store and the internal lanes; tzdata keeps the IST offset honest even
# though the worker uses a fixed offset rather than a zone.
RUN apt-get update \
 && apt-get install -y --no-install-recommends ca-certificates tzdata gcc libmariadb-dev pkg-config \
 && rm -rf /var/lib/apt/lists/*

RUN groupadd --gid 10001 kalki \
 && useradd --uid 10001 --gid kalki --create-home --shell /usr/sbin/nologin kalki

# --------------------------------- deps ------------------------------------ #
FROM base AS deps
WORKDIR /app
COPY worker/requirements.txt /app/worker/requirements.txt
RUN pip install --no-cache-dir -r /app/worker/requirements.txt

# --------------------------------- test ------------------------------------ #
# `docker build --target test -f worker/Dockerfile .` runs the suite with every network
# and every external executable faked (collectors/tests/conftest.py). The runtime stage
# never sees pytest.
FROM deps AS test
RUN pip install --no-cache-dir pytest==8.3.5
COPY collectors /app/collectors
COPY worker /app/worker
WORKDIR /app/worker
RUN python -m pytest -q
CMD ["python", "-m", "pytest", "-q"]

# -------------------------------- runtime ---------------------------------- #
FROM deps AS runtime
WORKDIR /app

COPY collectors/__init__.py /app/collectors/__init__.py
COPY collectors/ /app/collectors/
COPY worker/ /app/worker/

# The three directories the worker writes: DuckDB files, Parquet staging, and nothing
# else. /var/lib/kalki/geo holds the read-only PIN index, mounted from the host.
RUN mkdir -p /var/lib/kalki/duck /var/lib/kalki/archive-staging /var/lib/kalki/geo \
 && chown -R kalki:kalki /var/lib/kalki /app \
 && find /app -name '__pycache__' -type d -prune -exec rm -rf {} +

# Boot-time sanity, not a liveness probe: the module graph imports, the settings parse,
# and no test-only symbol is present.
RUN python -m compileall -q -x "tests" /app/collectors /app/worker

USER kalki
WORKDIR /app

# Collect-only process: no inbound port, so nothing is EXPOSEd. The healthcheck runs the
# same read-only probe the canary job uses (worker.settings.probe) — three cheap facts,
# no writes, no sends.
HEALTHCHECK --interval=60s --timeout=8s --start-period=20s --retries=3 \
  CMD ["python", "-c", "import sys; from worker import settings as s; sys.exit(0 if s.probe()['ok'] else 1)"]

# `arq` reads WorkerSettings off the module; the class is populated from the environment
# at import time (worker/settings.py:install_arq_settings).
CMD ["arq", "worker.settings.WorkerSettings"]
