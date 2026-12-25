#!/usr/bin/env bash
# Starts the API (background) and the web app (foreground). Ctrl+C stops both.
set -euo pipefail
cd "$(dirname "$0")"
export CLIP_API_PORT="${CLIP_API_PORT:-8010}"
STATUS_URL="http://127.0.0.1:$CLIP_API_PORT/api/v1/clip-hunter/status"

if [ ! -x .venv/bin/python ]; then python3 -m venv .venv; fi
./.venv/bin/python -m pip install -q -r backend/requirements.txt
./.venv/bin/python -m playwright install chromium
BROWSER_DIR="${PLAYWRIGHT_BROWSERS_PATH:-$HOME/.cache/ms-playwright}"
CHROMIUM_BIN="$(find "$BROWSER_DIR" -path '*/chrome-headless-shell-linux64/chrome-headless-shell' -print -quit)"
if [ -z "$CHROMIUM_BIN" ]; then
  echo "❌ Playwright Chromium was not installed."
  exit 1
fi
if ldd "$CHROMIUM_BIN" 2>/dev/null | grep -q 'not found'; then
  sudo -A ./.venv/bin/playwright install-deps chromium
fi
if ldd "$CHROMIUM_BIN" 2>/dev/null | grep -q 'not found'; then
  echo "❌ Playwright Chromium is missing system libraries."
  exit 1
fi
if [ ! -x web/node_modules/.bin/vite ]; then (cd web && npm install --no-audit --no-fund); fi
if [ ! -f backend/.env ]; then cp backend/.env.example backend/.env; fi

if curl -fs "$STATUS_URL" >/dev/null 2>&1; then
  echo "❌ Port $CLIP_API_PORT already runs a Clip Hunter API. Stop it first."
  exit 1
fi

./.venv/bin/python -m uvicorn clip_api:app --app-dir backend \
  --host 127.0.0.1 --port "$CLIP_API_PORT" > api.log 2>&1 &
API_PID=$!
trap 'kill "$API_PID" 2>/dev/null || true' EXIT

for _ in $(seq 1 30); do
  if curl -fs "$STATUS_URL" >/dev/null 2>&1; then break; fi
  if ! kill -0 "$API_PID" 2>/dev/null; then break; fi
  sleep 1
done

if ! kill -0 "$API_PID" 2>/dev/null || ! curl -fs "$STATUS_URL" >/dev/null 2>&1; then
  echo "❌ API did not start. Last lines of api.log:"
  tail -n 25 api.log
  exit 1
fi

echo "✅ API ready: $(curl -fs "$STATUS_URL")"
echo "👉 Port 5173 is forwarded as Private in VS Code."
if [ -n "${CODESPACE_NAME:-}" ]; then
  echo "🌐 Codespaces link: https://${CODESPACE_NAME}-5173.app.github.dev"
fi
echo "ℹ️ API port $CLIP_API_PORT is not forwarded directly."
cd web
npm run dev
