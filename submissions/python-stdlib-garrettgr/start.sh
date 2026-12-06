#!/usr/bin/env bash

# Runs the server in the _foreground_, configured only by the env vars in
# SPEC.md: SQLITE_PATH, TOKEN_SECRET, HOST, PORT.

set -euo pipefail
cd "$(dirname "$0")"
exec python3 -u server.py
