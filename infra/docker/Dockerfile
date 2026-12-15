# Mozaiks OSS Repo Host Image
# ============================
# Builds the installable `mozaiks` package and serves the first-party
# factory_app/ workspace through the `mozaiks serve` CLI entrypoint.
#
# This image is repo-local operational scaffolding for running Mozaiks OSS
# itself (Studio / platform / runtime hosts). It is not the generated-app
# deployment artifact family — see
# docs/architecture/deployment/oss-infra-and-generated-app-deployment.md.
#
# Build: docker build -t mozaiks-repo-host:latest -f infra/docker/Dockerfile .
# Run locally: docker run -p 127.0.0.1:8000:8000 --env-file .env -e AUTH_ANON_ACCESS=open mozaiks-repo-host:latest
# (With AUTH_ENABLED=false the host serves development access only to its own
# machine; the browser reaches a container through Docker's gateway, so a
# container needs AUTH_ANON_ACCESS=open, published on 127.0.0.1 only.)

# ------------------------------------------------------------------------------
# Stage 1: Builder — install the mozaiks package into a venv
# ------------------------------------------------------------------------------
FROM python:3.13-slim AS builder

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_DEFAULT_TIMEOUT=100

WORKDIR /build

# System deps needed for some Python packages
RUN apt-get update && apt-get install -y --no-install-recommends \
    build-essential \
    && rm -rf /var/lib/apt/lists/*

# Install into a virtual env we can copy into the runtime stage
RUN python -m venv /opt/venv
ENV PATH="/opt/venv/bin:$PATH"

# Package metadata required by pyproject.toml (dynamic version reads
# mozaiksai/version.py; readme/license-files reference README.md and LICENSE).
COPY pyproject.toml setup.py MANIFEST.in README.md LICENSE ./

# Canonical installable packages (mirrors setup.py PACKAGE_INCLUDES plus the
# chat-ui package_dir mapping to mozaiks_chat_ui).
COPY mozaiks/ ./mozaiks/
COPY mozaiksai/ ./mozaiksai/
COPY mozaiks_cli/ ./mozaiks_cli/
COPY logs/ ./logs/
COPY factory_app/ ./factory_app/
COPY web_shell/ ./web_shell/
COPY chat-ui/ ./chat-ui/

# Optional: the exact Mozaiks commit these sources were copied from. The build
# context has no .git, so this build cannot check the value. Build from the
# commit itself so it is true by construction:
#   rev="$(git rev-parse HEAD)"; git archive "$rev" | docker build -f infra/docker/Dockerfile \
#     --build-arg MOZAIKS_SOURCE_REVISION="$rev" -
# Never pass it to a build of a working folder. setup.py records it in the
# installed package, and Studio pins the apps it builds to that commit (handed
# out once the commit is on main on GitHub). Left empty, no revision is
# recorded and Studio refuses app downloads by name (RUNTIME_REVISION_UNKNOWN).
ARG MOZAIKS_SOURCE_REVISION=
RUN rm -f mozaiksai/_build_revision.json \
    && if [ -n "$MOZAIKS_SOURCE_REVISION" ]; then \
        printf '%s\n' "$MOZAIKS_SOURCE_REVISION" | grep -Eqx '[0-9a-f]{40}' \
            || { echo "MOZAIKS_SOURCE_REVISION must be a 40-character lowercase Git commit" >&2; exit 1; }; \
        printf '{"commit":"%s","schema_version":"mozaiks.source_revision.v1"}\n' "$MOZAIKS_SOURCE_REVISION" \
            > mozaiksai/_build_revision.json; \
    fi

# Install from pyproject.toml (the canonical dependency contract), not the
# standalone root requirements.txt, so the image always matches the package's
# real runtime dependencies (e.g. jsonschema, limits, jinja2).
RUN pip install --upgrade pip && pip install .

# ------------------------------------------------------------------------------
# Stage 2: Runtime — minimal image serving the first-party factory_app workspace
# ------------------------------------------------------------------------------
FROM python:3.13-slim AS runtime

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PATH="/opt/venv/bin:$PATH" \
    LOGS_BASE_DIR=/app/logs \
    DOCKERIZED=true

WORKDIR /app

# Installed mozaiks package (mozaiksai, mozaiks_cli, factory_app, logs, etc.)
COPY --from=builder /opt/venv /opt/venv

# Physical app workspace that `mozaiks serve .` resolves at runtime. This is
# the first-party Studio/builder workspace, not a generated app bundle.
COPY factory_app/ ./factory_app/

# Create non-root user for security and a writable logs directory
RUN mkdir -p /app/logs \
    && useradd --create-home --shell /bin/bash mozaiks \
    && chown -R mozaiks:mozaiks /app
USER mozaiks

# Health check
HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://localhost:8000/api/health')" || exit 1

EXPOSE 8000

# Serves the repo-local factory_app/ workspace through the Studio host by
# default. `mozaiks serve` binds 127.0.0.1 unless told otherwise; a container
# must listen on all interfaces for its published port to reach it. Override at
# `docker run` time, e.g.:
#   docker run ... mozaiks-repo-host:latest mozaiks serve . --host platform --listen 0.0.0.0
CMD ["mozaiks", "serve", ".", "--host", "studio", "--listen", "0.0.0.0"]
