#!/bin/bash
# Generate an SSH keypair for Docker test server access.
# Run once — the key stays in docker/ and is .gitignored.

set -e
cd "$(dirname "$0")"

if [ -f test-key ]; then
    echo "test-key already exists, skipping."
    exit 0
fi

ssh-keygen -t ed25519 -f test-key -N "" -C "throwback-docker-test"
echo "Generated: test-key / test-key.pub"
echo "These are for local Docker testing only — do not use in production."
