#!/bin/bash
set -e
cd "$(dirname "$0")"
if [ ! -f backend/.venv/bin/python ]; then
  echo 'Run the first-time setup in README.md first.'
  exit 1
fi
if [ ! -f frontend/dist/index.html ]; then
  echo 'Building frontend...'
  (cd frontend && npm ci && npm run build)
fi
cd backend
exec .venv/bin/python -m uvicorn app.main:app --host 127.0.0.1 --port 8000
