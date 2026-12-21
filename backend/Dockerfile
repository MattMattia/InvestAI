# Multi-stage backend image (L-04). Health checks are declared only in docker-compose.yml.
# runtime also runs the migrator and the Taskiq worker.

FROM python:3.11.18-slim AS builder
RUN apt-get update \
    && apt-get install -y --no-install-recommends build-essential libpq-dev \
    && rm -rf /var/lib/apt/lists/*
COPY requirements.txt .
RUN pip wheel --no-cache-dir --wheel-dir /wheels -r requirements.txt

FROM python:3.11.18-slim AS base
WORKDIR /app
ENV PYTHONPATH=/app \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1
RUN apt-get update \
    && apt-get install -y --no-install-recommends libpq5 \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd --gid 10001 investai \
    && useradd --uid 10001 --gid 10001 --create-home investai
RUN --mount=type=bind,from=builder,source=/wheels,target=/wheels \
    pip install --no-cache-dir --no-index --no-deps /wheels/*.whl
# Outside /app so the development bind mount does not hide it.
COPY --chmod=0755 docker-entrypoint.sh /usr/local/bin/docker-entrypoint.sh
USER 10001
ENTRYPOINT ["/usr/local/bin/docker-entrypoint.sh"]

# Development: the code arrives through a bind mount.
FROM base AS dev
USER root
RUN --mount=type=bind,source=requirements.txt,target=/tmp/requirements.txt \
    --mount=type=bind,source=requirements-dev.txt,target=/tmp/requirements-dev.txt \
    pip install --no-cache-dir -r /tmp/requirements-dev.txt
USER 10001
EXPOSE 8000
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--ws-max-size", "4096", "--ws-per-message-deflate", "false", "--reload"]

FROM base AS runtime
COPY --chown=10001:10001 alembic.ini ./
COPY --chown=10001:10001 alembic ./alembic
COPY --chown=10001:10001 app ./app
EXPOSE 8000
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--ws-max-size", "4096", "--ws-per-message-deflate", "false"]
