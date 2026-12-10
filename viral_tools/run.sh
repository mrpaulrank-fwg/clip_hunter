#!/usr/bin/env bash
# Starts the API (background) and the web app (foreground). Ctrl+C stops both.
set -euo pipefail
cd "$(dirname "$0")"
export CLIP_API_PORT="${CLIP_API_PORT:-8010}"
STATUS_URL="http://127.0.0.1:$CLIP_API_PORT/api/v1/clip-hunter/status"

if [ ! -x .venv/bin/python ]; then python3 -m venv .venv; fi
./.venv/bin/python -m pip install -q -r backend/requirements.txt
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
echo "👉 Open the PORTS tab, then port 5173. Keep the port Private."
cd web
npm run dev
