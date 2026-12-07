FROM ghcr.io/astral-sh/uv:python3.12-bookworm-slim

RUN apt-get update && \
    apt-get install -y --no-install-recommends \
        bash \
        ca-certificates \
        grep \
        gdal-bin \
        libgdal-dev \
        libgeos-dev \
        libproj-dev \
        libspatialindex-dev && \
    rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY pyproject.toml README.md LICENSE THIRD_PARTY_NOTICES.md hatch_build.py ./
COPY terraagent/ terraagent/
COPY bridge/ bridge/
RUN uv pip install --system --no-cache ".[sandbox]"

RUN useradd -m -u 1000 -s /bin/bash sandbox

USER sandbox
ENV HOME=/tmp
ENV PYTHONDONTWRITEBYTECODE=1
WORKDIR /workspace/sessions

CMD ["python", "-m", "terraagent.sandbox.worker"]
