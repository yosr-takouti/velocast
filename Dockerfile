# syntax=docker/dockerfile:1.7
#
# Two images from one file:
#   docker build --target api     -t velocast-api .
#   docker build --target trainer -t velocast-trainer .
# The API image only carries the slim MLflow client; the trainer gets the
# full training stack.

ARG PYTHON_VERSION=3.12

# ---------------------------------------------------------------- builders
FROM python:${PYTHON_VERSION}-slim AS base-build
ENV PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1
WORKDIR /build
RUN python -m venv /opt/venv
ENV PATH=/opt/venv/bin:$PATH
COPY pyproject.toml README.md ./
COPY src ./src

FROM base-build AS api-build
RUN pip install ".[serve]"

FROM base-build AS trainer-build
RUN pip install ".[train,orchestrate]"

# ---------------------------------------------------------------- runtime base
FROM python:${PYTHON_VERSION}-slim AS runtime
ENV PATH=/opt/venv/bin:$PATH \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    MLFLOW_DISABLE_TELEMETRY=true \
    PREFECT_SERVER_ANALYTICS_ENABLED=false \
    DO_NOT_TRACK=true
RUN useradd --create-home --uid 10001 app
WORKDIR /app

# ---------------------------------------------------------------- api
FROM runtime AS api
COPY --from=api-build /opt/venv /opt/venv
COPY service ./service
# Fallback when MLflow is unreachable: mount a model file here
ENV VELOCAST_LOCAL_MODEL=/app/artifacts/model.joblib
USER 10001
EXPOSE 8000
HEALTHCHECK --interval=15s --timeout=3s --start-period=20s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=2)"
# One process per pod: Kubernetes scales with more pods, and Prometheus
# metrics stay simple (no multiprocess mode).
CMD ["uvicorn", "service.app:app", "--host", "0.0.0.0", "--port", "8000"]

# ---------------------------------------------------------------- trainer
# Default command trains once. The compose "scheduler" service runs the same
# image with `python -m velocast.pipeline serve` for the weekly Prefect flow.
FROM runtime AS trainer
COPY --from=trainer-build /opt/venv /opt/venv
COPY scripts ./scripts
ENV VELOCAST_DATA_DIR=/app/data \
    VELOCAST_LOCAL_MODEL=/tmp/model.joblib
USER 10001
ENTRYPOINT ["velocast-train"]

# ---------------------------------------------------------------- mlflow
# MLflow server for EKS: adds the PostgreSQL driver and boto3 for S3 that the
# upstream image does not ship.
FROM python:${PYTHON_VERSION}-slim AS mlflow
ARG MLFLOW_VERSION=3.18.1
ENV PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1 \
    MLFLOW_DISABLE_TELEMETRY=true PYTHONUNBUFFERED=1
RUN pip install "mlflow==${MLFLOW_VERSION}" "psycopg2-binary>=2.9" "boto3>=1.34" \
    && useradd --create-home --uid 10001 app
USER 10001
EXPOSE 5000
CMD ["mlflow", "server", "--host", "0.0.0.0", "--port", "5000"]
