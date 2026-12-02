# Independent single-container installation; normal Compose stays unchanged.
FROM python:3.15-slim@sha256:8c13a3f37a6a5b71498228e902c4b9f51c1f7900d49fabf71f9a650c6120e0d0
WORKDIR /app
COPY requirements/ requirements/
COPY constraints.txt ./
COPY elixir/lease_plane/ elixir/lease_plane/
COPY elixir/unitares_sdk/ elixir/unitares_sdk/
COPY db/postgres/ db/postgres/
COPY docker/glama/install.sh docker/glama/install.sh
RUN bash docker/glama/install.sh
COPY docker/glama/supervise.py docker/glama/supervise.py
COPY src/ src/
COPY governance_core/ governance_core/
COPY agents/ agents/
COPY config/ config/
COPY dashboard/ dashboard/
COPY skills/ skills/
COPY VERSION .
ENV PATH="/opt/unitares/bin:/opt/elixir/bin:/usr/lib/postgresql/18/bin:$PATH" PYTHONUNBUFFERED=1
VOLUME ["/data"]
ENTRYPOINT ["/usr/bin/tini", "--", "/opt/unitares/bin/python", "/app/docker/glama/supervise.py"]
