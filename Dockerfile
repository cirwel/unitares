# UNITARES Governance MCP Server
#
# This image is intended to be run via the top-level docker-compose.yml,
# which wires it up to the postgres-age and redis services.
#
# Build standalone (rare):
#   docker build -t unitares-governance .
#
# Run standalone (requires external Postgres+AGE):
#   docker run -p 8767:8767 \
#     -e DB_POSTGRES_URL=postgresql://... \
#     -e UNITARES_BIND_ALL_INTERFACES=1 \
#     unitares-governance

# Pinned by digest, not just the floating `3.15-slim` tag: the governance core
# is a numpy ODE, and a Docker Hub rebuild of the tag (new libm/BLAS) can shift
# float results enough to move a verdict near a threshold. Dependabot-docker is
# configured to bump this digest with the Docker Quickstart job validating each
# bump (see .github/dependabot.yml). This is the reproducibility *bridge* — the
# robustness fix is continuous verdict blending (docs/proposals/archive/continuous-verdict-blending-v0.md).
FROM python:3.15-slim@sha256:8c13a3f37a6a5b71498228e902c4b9f51c1f7900d49fabf71f9a650c6120e0d0

WORKDIR /app

# System deps for asyncpg, sentence-transformers, etc.
RUN apt-get update && apt-get install -y --no-install-recommends \
    curl \
    && rm -rf /var/lib/apt/lists/*

# Install Python deps first for better layer caching. constraints.txt pins
# drift-bitten deps to the production resolution so published images cannot
# silently pick up a newer release than the fleet runs.
COPY requirements/ requirements/
COPY constraints.txt ./
RUN pip install --no-cache-dir -r requirements/docker.txt -c constraints.txt

# Semantic search is opt-in: docker-compose.full.yml builds with
# INSTALL_EMBEDDINGS=1. torch comes from the CPU wheel index first, because the
# default Linux wheel pulls the NVIDIA CUDA stack (several GB) whether or not a
# GPU exists. The published image keeps the default, 0.
ARG INSTALL_EMBEDDINGS=0
RUN if [ "$INSTALL_EMBEDDINGS" = "1" ]; then \
        pip install --no-cache-dir --index-url https://download.pytorch.org/whl/cpu torch \
        && pip install --no-cache-dir "sentence-transformers>=2.2.0,<7.0.0" -c constraints.txt; \
    fi

# Copy application code. governance_core/ was folded back into this repo
# in 2026-04-24 (was previously a separate compiled wheel) — no wheel install.
COPY src/ src/
COPY governance_core/ governance_core/
# Runtime SDK, shared helpers, and the opt-in orchestrated reviewer are supported
# server dependencies. Reference residents and deployment extensions are installed
# separately by the deployment that selects them.
COPY agents/sdk/ agents/sdk/
COPY agents/common/ agents/common/
COPY agents/dialectic_reviewer/ agents/dialectic_reviewer/
RUN pip install --no-cache-dir --no-deps ./agents/sdk
COPY config/ config/
COPY dashboard/ dashboard/
COPY skills/ skills/
COPY VERSION .

# The image carries no .git, so /health could not name its build ("unknown").
# The release workflow passes the commit it built; it is stored under its own
# name because docker-compose.yml forwards UNITARES_BUILD_SHA, empty when the
# operator sets none, which would blank a value baked under that name. Declared
# after the code copies so a new sha does not invalidate the layers above.
ARG UNITARES_BUILD_SHA=
ENV UNITARES_IMAGE_BUILD_SHA=${UNITARES_BUILD_SHA}

EXPOSE 8767

# Bind 0.0.0.0 inside the container so the host port mapping works. The
# server still does host/origin allowlisting via UNITARES_MCP_ALLOWED_HOSTS.
ENV UNITARES_BIND_ALL_INTERFACES=1
ENV UNITARES_MCP_ALLOWED_HOSTS=localhost,127.0.0.1
ENV UNITARES_MCP_ALLOWED_ORIGINS=http://localhost:8767,http://127.0.0.1:8767

CMD ["python", "src/mcp_server.py", "--host", "0.0.0.0", "--port", "8767", "--force"]
