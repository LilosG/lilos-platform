#!/bin/sh
set -eu

: "${LILOS_RELEASE:?LILOS_RELEASE is required}"

exec python -m apps.scheduler
