#!/bin/sh
set -eu

: "${LILOS_RELEASE:?LILOS_RELEASE is required}"

alembic upgrade head

export LILOS_DATABASE_URL="$LILOS_MIGRATION_DATABASE_URL"

python -m scripts.seed_industries
python -m scripts.seed_access_catalog
python -m scripts.seed_administration_catalog
python -m scripts.seed_integration_providers
python -m scripts.seed_publishing_target_contracts
