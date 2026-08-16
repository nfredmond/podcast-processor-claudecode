#!/usr/bin/env bash
# Launch the Episode Studio. First run bootstraps a pinned Python env with
# faster-whisper (GPU transcription); every run just starts the local server
# and opens your browser.
set -euo pipefail

cd "$(dirname "$(readlink -f "$0")")"

PORT="${GVP_PORT:-8190}"
VENV=".venv"
PY="$VENV/bin/python"

need_bootstrap=0
if [ ! -x "$PY" ]; then
  need_bootstrap=1
elif ! "$PY" -c "import faster_whisper" >/dev/null 2>&1; then
  need_bootstrap=1
fi

if [ "$need_bootstrap" = "1" ]; then
  echo "==> First-time setup: building transcription environment (this downloads a few hundred MB once)…"
  if ! command -v uv >/dev/null 2>&1; then
    echo "ERROR: 'uv' is required for setup. Install it from https://docs.astral.sh/uv/ and re-run." >&2
    exit 1
  fi
  uv venv --python 3.12 "$VENV"
  uv pip install --python "$PY" \
    "faster-whisper==1.2.0" "nvidia-cublas-cu12" "nvidia-cudnn-cu12==9.*" requests
  echo "==> Setup complete."
fi

# Warn (don't block) on missing external tools.
command -v ffmpeg  >/dev/null 2>&1 || echo "WARN: ffmpeg not found on PATH — install with: sudo apt install ffmpeg"
command -v claude  >/dev/null 2>&1 || echo "WARN: claude CLI not found — summaries will be unavailable"

URL="http://127.0.0.1:${PORT}/"

# Clicking the desktop icon twice shouldn't crash on "address already in use" —
# if a studio is already serving, just bring its tab up and exit.
if command -v curl >/dev/null 2>&1 && curl -sf -m 2 "${URL}api/health" >/dev/null 2>&1; then
  echo "==> Episode Studio is already running at ${URL} — opening it."
  command -v xdg-open >/dev/null 2>&1 && xdg-open "$URL" >/dev/null 2>&1 || true
  exit 0
fi

echo "==> Starting Episode Studio at ${URL}"

# Open the browser shortly after the server comes up.
( sleep 1.5; command -v xdg-open >/dev/null 2>&1 && xdg-open "$URL" >/dev/null 2>&1 || true ) &

exec "$PY" app.py
