#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.." || exit 1

IMAGE_NAME="terraagent-test"

echo "=== Building Docker image ==="
docker build -t "$IMAGE_NAME" .

echo ""
echo "=== Running 'terraagent onboard' ==="
docker run --name terraagent-test-run "$IMAGE_NAME" onboard

echo ""
echo "=== Running 'terraagent status' ==="
STATUS_OUTPUT=$(docker commit terraagent-test-run terraagent-test-onboarded > /dev/null && \
    docker run --rm terraagent-test-onboarded status 2>&1) || true

echo "$STATUS_OUTPUT"

echo ""
echo "=== Validating output ==="
PASS=true

check() {
    if echo "$STATUS_OUTPUT" | grep -q "$1"; then
        echo "  PASS: found '$1'"
    else
        echo "  FAIL: missing '$1'"
        PASS=false
    fi
}

check "TerraAgent Status"
check "TerraAgentConfig:"
check "Data root:"
check "Sandbox runner:"
check "Model:"
check "OpenRouter:"
check "Anthropic:"
check "OpenAI:"

echo ""
if $PASS; then
    echo "=== All checks passed ==="
else
    echo "=== Some checks FAILED ==="
    exit 1
fi

# Cleanup
echo ""
echo "=== Cleanup ==="
docker rm -f terraagent-test-run 2>/dev/null || true
docker rmi -f terraagent-test-onboarded 2>/dev/null || true
docker rmi -f "$IMAGE_NAME" 2>/dev/null || true
echo "Done."
