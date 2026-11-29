#!/usr/bin/env bash
set -euo pipefail

cd "$(dirname "$0")"
mkdir -p tmp .cache .cache/config .cache/data .playwright .local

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

rm -rf "$TMPDIR"/pip-* "$TMPDIR"/playwright* "$TMPDIR"/pw_* "$TMPDIR"/*.zip || true

python3 -m pip install --no-cache-dir --upgrade --prefix .local -r requirements.txt \
  'curl-cffi>=0.7.0' 'libtorrent>=2.0.9' 'playwright>=1.48.0' || \
python3 -m pip install --no-cache-dir --upgrade --user -r requirements.txt \
  'curl-cffi>=0.7.0' 'libtorrent>=2.0.9' 'playwright>=1.48.0' || \
python3 -m pip install --no-cache-dir --upgrade -r requirements.txt \
  'curl-cffi>=0.7.0' 'libtorrent>=2.0.9' 'playwright>=1.48.0'

# Instalar Chromium Headless Shell usando disco persistente (nunca /tmp)
export PYTHONPATH="$(pwd)/.local/lib/python$(python3 -c 'import sys; print(f"{sys.version_info.major}.{sys.version_info.minor}")')/site-packages:${PYTHONPATH:-}"
python3 -m playwright install chromium --only-shell || \
python3 -m playwright install chromium || true

rm -rf "$TMPDIR"/pip-* "$TMPDIR"/playwright* "$TMPDIR"/pw_* "$TMPDIR"/*.zip || true
echo "Dependencias y Chromium Headless instalados fuera de /tmp (PLAYWRIGHT_BROWSERS_PATH=$PLAYWRIGHT_BROWSERS_PATH)."
