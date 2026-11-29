#!/usr/bin/env bash
set -euo pipefail

cd "$(dirname "$0")"
mkdir -p data temp_work temp_links data/workspace tmp .cache .cache/config .cache/data .playwright .local

if [ -z "${TMPDIR:-}" ] || [[ "${TMPDIR}" == /tmp* ]] || [[ "${TMPDIR}" == /var/tmp* ]]; then
  export TMPDIR="$(pwd)/tmp"
fi
export TEMP="$TMPDIR"
export TMP="$TMPDIR"
export PIP_CACHE_DIR="$(pwd)/.cache/pip"
export XDG_CACHE_HOME="$(pwd)/.cache"
export XDG_CONFIG_HOME="$(pwd)/.cache/config"
export XDG_DATA_HOME="$(pwd)/.cache/data"
export PLAYWRIGHT_BROWSERS_PATH="$(pwd)/.playwright"
export npm_config_cache="$(pwd)/.cache/npm"

exec python3 supervisor.py
