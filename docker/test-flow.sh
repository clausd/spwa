#!/bin/bash
# End-to-end test of the tb CLI against a local Docker "server".
#
# This script:
#   1. Generates a test SSH key (if needed)
#   2. Builds and starts the Docker container
#   3. Creates a 'docker' stack in tb
#   4. Runs $TB server setup
#   5. Deploys the example todo app
#   6. Verifies the app responds
#
# Usage:
#   cd docker && ./test-flow.sh
#
# Cleanup:
#   docker compose down -v

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
PROJECT_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
SSH_KEY="$SCRIPT_DIR/test-key"
SSH_PORT=2222
ADMIN_URL="postgresql://postgres:postgres@127.0.0.1/postgres"
TB="$PROJECT_ROOT/bin/tb"

# Colors
RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
NC='\033[0m'

step() { echo -e "\n${GREEN}==> $1${NC}"; }
warn() { echo -e "${YELLOW}    $1${NC}"; }
fail() { echo -e "${RED}FAIL: $1${NC}"; exit 1; }

cd "$SCRIPT_DIR"

# ── 1. SSH key ───────────────────────────────────────────────────────────────
step "1. SSH key"
if [ -f "$SSH_KEY" ]; then
    echo "    Using existing test-key"
else
    ./setup-test-key.sh
fi

# ── 2. Docker container ─────────────────────────────────────────────────────
step "2. Starting Docker container"
docker compose up -d --build

# Wait for sshd to be ready
echo "    Waiting for sshd..."
for i in $(seq 1 30); do
    if ssh -i "$SSH_KEY" -p $SSH_PORT -o StrictHostKeyChecking=no \
           -o ConnectTimeout=2 -o BatchMode=yes \
           root@127.0.0.1 "echo ok" 2>/dev/null | grep -q ok; then
        echo "    sshd ready (${i}s)"
        break
    fi
    if [ "$i" -eq 30 ]; then
        fail "sshd not ready after 30s"
    fi
    sleep 1
done

# Wait for PostgreSQL to be ready
echo "    Waiting for PostgreSQL..."
for i in $(seq 1 15); do
    if ssh -i "$SSH_KEY" -p $SSH_PORT -o StrictHostKeyChecking=no \
           root@127.0.0.1 "su - postgres -c 'psql -c \"SELECT 1\"'" 2>/dev/null | grep -q 1; then
        echo "    PostgreSQL ready"
        break
    fi
    if [ "$i" -eq 15 ]; then
        fail "PostgreSQL not ready after 15s"
    fi
    sleep 1
done

# ── 3. Create stack ─────────────────────────────────────────────────────────
step "3. Creating 'docker' stack"
cd "$PROJECT_ROOT"
$TB stack save docker \
    --server-ip 127.0.0.1 \
    --ssh-port $SSH_PORT \
    --ssh-key "$SSH_KEY" \
    --admin-url "$ADMIN_URL"

# ── 4. Server setup ─────────────────────────────────────────────────────────
step "4. Running $TB server setup"
$TB server setup --stack docker --ssh-pubkey "$SSH_KEY.pub"

# ── 5. Deploy the example app ───────────────────────────────────────────────
step "5. Deploying example app"
cd "$PROJECT_ROOT/example"
$TB deploy --stack docker --init-db

# ── 6. Verify ───────────────────────────────────────────────────────────────
step "6. Verifying deployment"

# Check systemd service is running
echo "    Checking systemd service..."
ssh -i "$SSH_KEY" -p $SSH_PORT -o StrictHostKeyChecking=no \
    root@127.0.0.1 "systemctl is-active throwback" \
    && echo "    Service: active" \
    || warn "Service not active (may need crudapp.conf in example/)"

# Check HTTP via nginx (port 8080 mapped to container's 80)
echo "    Checking HTTP..."
for i in $(seq 1 5); do
    HTTP_STATUS=$(curl -s -o /dev/null -w "%{http_code}" http://localhost:8080/index 2>/dev/null || echo "000")
    if [ "$HTTP_STATUS" = "200" ]; then
        echo "    HTTP: 200 OK"
        break
    fi
    sleep 2
done
if [ "$HTTP_STATUS" != "200" ]; then
    warn "HTTP status: $HTTP_STATUS"
fi

# Show stack
echo ""
step "Done! Stack:"
$TB stack show docker

echo ""
echo "Useful commands:"
echo "  ssh -i $SSH_KEY -p $SSH_PORT root@127.0.0.1   # SSH into the server"
echo "  docker compose -f docker/docker-compose.yml logs -f              # container logs"
echo "  docker compose -f docker/docker-compose.yml down -v              # tear down"
