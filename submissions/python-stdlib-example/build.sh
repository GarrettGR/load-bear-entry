#!/usr/bin/env bash

# Runs as a normal user (from this directory) -- compile / fetch pinned deps

set -euo pipefail
cd "$(dirname "$0")"
python3 -m py_compile server.py
