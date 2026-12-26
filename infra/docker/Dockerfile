# UNVERIFIED: not built in the offline authoring environment.  docker build -f infra/docker/Dockerfile -t rootlens .
FROM python:3.12-slim AS builder
ENV PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1
WORKDIR /build
COPY pyproject.toml requirements.lock ./
COPY src ./src
RUN python -m venv /opt/venv && /opt/venv/bin/pip install -c requirements.lock ".[api,db,queue,otel]"

FROM python:3.12-slim AS runtime
ENV PATH=/opt/venv/bin:$PATH PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
RUN useradd --system --uid 10001 --no-create-home rootlens
COPY --from=builder /opt/venv /opt/venv
# Migration files are part of the image so `alembic upgrade head` (or scripts/migrate.py) can run
# against a deployed database without shipping source or a build toolchain.
WORKDIR /app
COPY alembic ./alembic
COPY alembic.ini ./
COPY scripts/migrate.py ./scripts/migrate.py
USER 10001
EXPOSE 8000
# /readyz checks PostgreSQL and Redis (and therefore schema readiness in this dev setup), unlike /healthz.
HEALTHCHECK --interval=15s --timeout=3s --retries=3 --start-period=15s CMD python -c "import urllib.request;urllib.request.urlopen('http://127.0.0.1:8000/readyz',timeout=2)" || exit 1
# API (default). The worker overrides the command: python -m rootlens.integrations.worker
CMD ["uvicorn", "rootlens.integrations.fastapi_app:app_factory", "--factory", "--host", "0.0.0.0", "--port", "8000"]
