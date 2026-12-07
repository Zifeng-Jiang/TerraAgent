FROM ghcr.io/astral-sh/uv:python3.12-bookworm-slim

# Install Node.js 20 for the WhatsApp bridge
RUN apt-get update && \
    apt-get install -y --no-install-recommends curl ca-certificates gnupg git openssh-client && \
    mkdir -p /etc/apt/keyrings && \
    curl -fsSL https://deb.nodesource.com/gpgkey/nodesource-repo.gpg.key | gpg --dearmor -o /etc/apt/keyrings/nodesource.gpg && \
    echo "deb [signed-by=/etc/apt/keyrings/nodesource.gpg] https://deb.nodesource.com/node_20.x nodistro main" > /etc/apt/sources.list.d/nodesource.list && \
    apt-get update && \
    apt-get install -y --no-install-recommends nodejs && \
    apt-get purge -y gnupg && \
    apt-get autoremove -y && \
    rm -rf /var/lib/apt/lists/*

WORKDIR /app

# Install Python dependencies first (cached layer). Hatch reads the custom build
# hook from hatch_build.py even for this metadata-only install.
COPY pyproject.toml README.md LICENSE THIRD_PARTY_NOTICES.md hatch_build.py ./
RUN mkdir -p terraagent bridge && touch terraagent/__init__.py && \
    uv pip install --system --no-cache . && \
    rm -rf terraagent bridge

COPY TerraAgent_logo.png TerraAgent_logo_page.png ./
COPY webui/ webui/
# Build brand assets + webui dist (public/ -> dist/). .dockerignore excludes */dist/ so this
# must run inside the image; hatch skip avoids a second redundant webui build on pip install.
RUN python3 webui/scripts/build_brand_assets.py && \
    cd webui && npm ci && npm run build

# Python and bridge changes do not invalidate the comparatively expensive WebUI layer.
COPY terraagent/ terraagent/
COPY bridge/ bridge/
ENV TERRAAGENT_SKIP_WEBUI_BUILD=1
RUN uv pip install --system --no-cache .

# # Build the WhatsApp bridge
# WORKDIR /app/bridge
# RUN git config --global --add url."https://github.com/".insteadOf ssh://git@github.com/ && \
#     git config --global --add url."https://github.com/".insteadOf git@github.com: && \
#     npm install && npm run build
# WORKDIR /app

# Create non-root user and config directory
RUN useradd -m -u 1000 -s /bin/bash terraagent && \
    mkdir -p /home/terraagent/.terraagent && \
    chown -R terraagent:terraagent /home/terraagent /app

COPY entrypoint.sh /usr/local/bin/entrypoint.sh
RUN sed -i 's/\r$//' /usr/local/bin/entrypoint.sh && chmod 0755 /usr/local/bin/entrypoint.sh

USER terraagent
ENV HOME=/home/terraagent

# Gateway health endpoint and optional WebUI/WebSocket channel ports
EXPOSE 18790 8765

ENTRYPOINT ["entrypoint.sh"]
CMD ["status"]
