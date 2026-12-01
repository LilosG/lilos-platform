#!/bin/sh
set -eu

: "${LILOS_RELEASE:?LILOS_RELEASE is required}"

exec python -m uvicorn apps.api.app.main:app \
  --host 0.0.0.0 \
  --port "${PORT:-10000}"
