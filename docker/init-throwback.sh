#!/bin/bash
# One-time init for the throwback test container.
# Runs as a systemd oneshot after PostgreSQL starts.
set -e

# ── SSH key injection ────────────���────────────────────────��──────────────────
if [ -f /tmp/test-key.pub ]; then
    cp /tmp/test-key.pub /root/.ssh/authorized_keys
    chmod 600 /root/.ssh/authorized_keys
    echo "init-throwback: SSH key installed"
fi

# ── Wait for PostgreSQL to accept connections ────────────────────────────────
echo "init-throwback: waiting for PostgreSQL..."
for i in $(seq 1 30); do
    if su - postgres -c "psql -c 'SELECT 1'" >/dev/null 2>&1; then
        break
    fi
    sleep 1
done

# ── Set PostgreSQL admin password ────────────────────────���───────────────────
su - postgres -c "psql -c \"ALTER USER postgres PASSWORD 'postgres'\""
echo "init-throwback: PostgreSQL ready (user=postgres, pass=postgres)"
