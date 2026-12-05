#!/usr/bin/env bash

# Runs once, as root, on a clean Ubuntu 24.04 box -- use to install system 
# packages your build needs

# HINT: Pin versions where you can

set -euo pipefail
export DEBIAN_FRONTEND=noninteractive
apt-get update -y
apt-get install -y --no-install-recommends python3
