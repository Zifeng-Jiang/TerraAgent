#!/bin/sh
dir="$HOME/.terraagent"
if [ -d "$dir" ] && [ ! -w "$dir" ]; then
    owner_uid=$(stat -c %u "$dir" 2>/dev/null || stat -f %u "$dir" 2>/dev/null)
    cat >&2 <<EOF
Error: $dir is not writable (owned by UID $owner_uid, running as UID $(id -u)).

Fix (pick one):
  Host:   sudo chown -R 1000:1000 ~/.terraagent
  Docker: docker run --user \$(id -u):\$(id -g) ...
  Podman: podman run --userns=keep-id ...
EOF
    exit 1
fi
# Map .env OPENAI_* (env_file) to terraagent provider settings. Compose ${OPENAI_API_KEY}
# interpolation reads the host shell first, so never rely on it for secrets.
if [ -n "${OPENAI_API_KEY:-}" ]; then
    export TERRAAGENT_PROVIDERS__CUSTOM__API_KEY="$OPENAI_API_KEY"
fi
if [ -n "${OPENAI_API_BASE:-}" ]; then
    export TERRAAGENT_PROVIDERS__CUSTOM__API_BASE="$OPENAI_API_BASE"
fi
if [ -n "${OPENAI_MODEL:-}" ]; then
    export TERRAAGENT_AGENTS__DEFAULTS__MODEL="$OPENAI_MODEL"
fi
exec terraagent "$@"
