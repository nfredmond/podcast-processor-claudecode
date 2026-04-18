#!/usr/bin/env bash
# Launch the Welcome to Grass Valley episode processor GUI.
set -euo pipefail

cd "$(dirname "$0")"

if [ ! -d .venv ]; then
  echo "[setup] creating virtualenv..."
  python3 -m venv .venv
fi

source .venv/bin/activate

if [ ! -f .venv/.deps-ok ] || [ requirements.txt -nt .venv/.deps-ok ]; then
  echo "[setup] installing dependencies..."
  pip install --upgrade pip >/dev/null
  pip install -r requirements.txt
  touch .venv/.deps-ok
fi

PORT="${GVP_PORT:-8190}"
URL="http://127.0.0.1:${PORT}"

(
  sleep 1
  if command -v xdg-open >/dev/null 2>&1; then
    xdg-open "$URL" >/dev/null 2>&1 || true
  fi
) &

exec python app.py
