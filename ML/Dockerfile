# Decision API (ML/src/service). Build context is the repository root, because the image needs
# docs/contracts (the schemas and the OpenAPI document) and ML/config/config.toml.
#
# The site configuration (garden.toml: zones and site soils; devices.toml:
# probe calibrations) is NOT in the image: mount a folder holding both at /config (read-only).
# The API reloads them when they change, so zones, soils and devices are added without a rebuild:
# (both at the repository root, so mount the repository):
#   docker run -v "$PWD:/config:ro" -p 8080:8080 smart-gardening/decision-api
#   docker build -f ML/Dockerfile -t smart-gardening/decision-api .
# infra/server/docker-compose.yml does this for you.

# --- build: install the pinned dependencies into a virtualenv ---------------------------------
FROM python:3.12.14-slim-trixie AS build

ENV PIP_DISABLE_PIP_VERSION_CHECK=1 PIP_NO_CACHE_DIR=1
COPY ML/requirements-api.txt /tmp/requirements.txt
RUN python -m venv /venv && /venv/bin/pip install -r /tmp/requirements.txt

# --- runtime: the virtualenv, the production packages, their configuration and the contract ---
FROM python:3.12.14-slim-trixie

# The code finds the repository root three levels above ML/src/core, so /app mirrors the repo.
ENV PATH=/venv/bin:$PATH \
    PYTHONPATH=/app/ML/src \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    API_PORT=8080 \
    ML_SITE_CONFIG_DIR=/config

RUN useradd --system --uid 10002 --no-create-home --shell /usr/sbin/nologin decision

COPY --from=build /venv /venv
WORKDIR /app
COPY docs/contracts/*.schema.json docs/contracts/decision_api.openapi.yaml /app/docs/contracts/
COPY ML/config/config.toml /app/ML/config/
COPY ML/src/core /app/ML/src/core
COPY ML/src/connectors /app/ML/src/connectors
COPY ML/src/garden /app/ML/src/garden
COPY ML/src/training /app/ML/src/training
COPY ML/src/control /app/ML/src/control
COPY ML/src/service /app/ML/src/service

USER 10002
EXPOSE 8080

HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
  CMD ["python", "-c", "import os, urllib.request; urllib.request.urlopen(f'http://127.0.0.1:{os.environ[\"API_PORT\"]}/healthz', timeout=4)"]

CMD ["python", "-m", "service"]
