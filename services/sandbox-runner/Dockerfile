FROM ghcr.io/astral-sh/uv:python3.12-bookworm-slim

RUN apt-get update && \
    apt-get install -y --no-install-recommends ca-certificates docker.io && \
    rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY pyproject.toml README.md LICENSE THIRD_PARTY_NOTICES.md hatch_build.py ./
COPY terraagent/ terraagent/
COPY bridge/ bridge/
RUN uv pip install --system --no-cache ".[api]"

ENV TERRAAGENT_SANDBOX_RUNNER_PORT=8787
EXPOSE 8787

CMD ["python", "-m", "terraagent.sandbox.service"]
