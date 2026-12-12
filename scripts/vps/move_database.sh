#!/usr/bin/env bash
# One-time move of the LILOs database from Supabase us-west-2 (Oregon) to the Supabase
# project next to the VPS. Run on the VPS as root:
#
#   NEW_REF=<project ref> NEW_PASSWORD=<lilos_app password> bash move_database.sh
#
# What it does, in order:
#   1. Reads the current database URL from /opt/lilos/env and checks both databases answer.
#   2. Takes the deploy lock so no deploy runs during the move, and stops the LILOs services.
#   3. Copies the public schema (all LILOs data) with pg_dump/pg_restore (PostgreSQL 17).
#   4. Compares the exact row count of every table in both databases.
#   5. Points every LILOs env file at the new database and starts the same release.
#   6. Waits for the API to report ready.
# Any failure before step 5 restarts the old stack unchanged. A failure after step 5 puts
# the old env files back and restarts on the old database. The old database is only read.
set -Eeuo pipefail

: "${NEW_REF:?NEW_REF is required}"
: "${NEW_PASSWORD:?NEW_PASSWORD is required}"
[[ $NEW_REF =~ ^[a-z0-9]{20}$ ]] || { echo "NEW_REF must be a 20-character project ref"; exit 1; }
[[ $(id -u) -eq 0 ]] || { echo "run as root (sudo)"; exit 1; }

ROOT=/opt/lilos
ENV_DIR=$ROOT/env
STATE_DIR=$ROOT/state
COMPOSE_FILE=$ROOT/app/infrastructure/vps/compose.yaml
SERVICES=(lilos-api lilos-worker lilos-scheduler lilos-hermes)
PG_IMAGE=postgres:17
WORK=/root/lilos-db-move-$(date -u +%Y%m%dT%H%M%SZ)
PHASE=checking

log() { printf '%s move: %s\n' "$(date -u +%H:%M:%S)" "$*"; }
compose() { docker compose -f "$COMPOSE_FILE" "$@"; }

RELEASE=$(cat "$STATE_DIR/current")
[[ $RELEASE =~ ^[0-9a-f]{40}$ ]] || { echo "cannot read the running release"; exit 1; }
export LILOS_RELEASE=$RELEASE

install -d -m 700 "$WORK"
cp -a "$ENV_DIR" "$WORK/env.backup"
log "running release $RELEASE; env backup in $WORK/env.backup"

# --- 1. Connection details -------------------------------------------------------------
SOURCE_URL=$(grep -h -E '^LILOS_MIGRATION_DATABASE_URL=' "$ENV_DIR/api.env" | tail -n 1 | cut -d= -f2- || true)
[[ -n $SOURCE_URL ]] || SOURCE_URL=$(grep -h -E '^LILOS_DATABASE_URL=' "$ENV_DIR/api.env" | tail -n 1 | cut -d= -f2-)
SOURCE_URL=${SOURCE_URL%\"}; SOURCE_URL=${SOURCE_URL#\"}; SOURCE_URL=${SOURCE_URL%\'}; SOURCE_URL=${SOURCE_URL#\'}
[[ -n $SOURCE_URL ]] || { echo "no LILOS_DATABASE_URL in $ENV_DIR/api.env"; exit 1; }

read -r SRC_HOST SRC_PORT SRC_USER SRC_DB < <(python3 - "$SOURCE_URL" <<'PY'
import sys
from urllib.parse import urlsplit, unquote
u = urlsplit(sys.argv[1])
print(u.hostname, u.port or 5432, unquote(u.username or ""), (u.path or "/postgres").lstrip("/") or "postgres")
PY
)
SRC_PASSWORD=$(python3 - "$SOURCE_URL" <<'PY'
import sys
from urllib.parse import urlsplit, unquote
print(unquote(urlsplit(sys.argv[1]).password or ""))
PY
)
NEW_USER="lilos_app.$NEW_REF"

psql_run() { # host port user password db sql
    PGPASSWORD="$4" docker run --rm --network host -e PGPASSWORD -e PGSSLMODE=require "$PG_IMAGE" \
        psql -h "$1" -p "$2" -U "$3" -d "$5" -v ON_ERROR_STOP=1 -At -c "$6"
}
src_sql() { psql_run "$SRC_HOST" "$SRC_PORT" "$SRC_USER" "$SRC_PASSWORD" "$SRC_DB" "$1"; }

docker pull -q "$PG_IMAGE" >/dev/null
src_sql 'select 1' >/dev/null || { echo "cannot connect to the current database"; exit 1; }
log "current database answers ($SRC_HOST)"

NEW_HOST=""
for candidate in aws-0-eu-central-1.pooler.supabase.com aws-1-eu-central-1.pooler.supabase.com; do
    if psql_run "$candidate" 5432 "$NEW_USER" "$NEW_PASSWORD" postgres 'select 1' >/dev/null 2>&1; then
        NEW_HOST=$candidate
        break
    fi
done
[[ -n $NEW_HOST ]] || { echo "cannot connect to the new database as $NEW_USER"; exit 1; }
new_sql() { psql_run "$NEW_HOST" 5432 "$NEW_USER" "$NEW_PASSWORD" postgres "$1"; }
[[ $(new_sql "select count(*) from pg_tables where schemaname='public'") == 0 ]] \
    || { echo "the new database already has tables in public; refusing to copy over them"; exit 1; }
log "new database answers ($NEW_HOST) and is empty"

# --- 2. Lock and stop ------------------------------------------------------------------
exec 9>"$STATE_DIR/deploy.lock"
flock -w 1800 9 || { echo "a deploy holds the lock"; exit 1; }

restore_old() {
    local code=$?
    trap - ERR
    if [[ $PHASE == switched ]]; then
        log "FAILED after the switch: putting the old env files back"
        rm -rf "$ENV_DIR" && cp -a "$WORK/env.backup" "$ENV_DIR"
    fi
    if [[ $PHASE != checking ]]; then
        log "FAILED: restarting LILOs on the old database"
        compose up --detach --no-build --force-recreate "${SERVICES[@]}" || true
    fi
    log "the old database was not changed. Details: $WORK"
    exit "$code"
}
trap restore_old ERR

PHASE=stopped
log "stopping ${SERVICES[*]}"
compose stop "${SERVICES[@]}"

# --- 3. Copy ---------------------------------------------------------------------------
log "copying the database (about 6 GB; this is the long step)"
PGPASSWORD="$SRC_PASSWORD" docker run --rm --network host -v "$WORK:/work" -e PGPASSWORD -e PGSSLMODE=require \
    "$PG_IMAGE" pg_dump -h "$SRC_HOST" -p "$SRC_PORT" -U "$SRC_USER" -d "$SRC_DB" \
    --schema=public --no-owner --no-privileges --format=directory --jobs=4 \
    --file=/work/dump
log "dump done ($(du -sh "$WORK/dump" | cut -f1)); restoring"
# The new project already has the public schema (owned by Supabase); restore everything else.
docker run --rm -v "$WORK:/work" "$PG_IMAGE" pg_restore --list /work/dump \
    | grep -v -E ' SCHEMA - public | COMMENT - SCHEMA public ' >"$WORK/restore.list"
PGPASSWORD="$NEW_PASSWORD" docker run --rm --network host -v "$WORK:/work" -e PGPASSWORD -e PGSSLMODE=require \
    "$PG_IMAGE" pg_restore -h "$NEW_HOST" -p 5432 -U "$NEW_USER" -d postgres \
    --no-owner --no-privileges --jobs=4 --exit-on-error --use-list=/work/restore.list /work/dump

# --- 4. Verify -------------------------------------------------------------------------
log "comparing row counts table by table"
COUNT_SQL="select string_agg(format('select %L, count(*) from public.%I', tablename, tablename), ' union all ' order by tablename) from pg_tables where schemaname='public'"
src_sql "$(src_sql "$COUNT_SQL")" | sort >"$WORK/counts.old"
new_sql "$(src_sql "$COUNT_SQL")" | sort >"$WORK/counts.new"
if ! diff -u "$WORK/counts.old" "$WORK/counts.new"; then
    echo "row counts differ"
    false
fi
INDEX_SQL="select count(*) from pg_indexes where schemaname='public'"
CON_SQL="select count(*) from pg_constraint c join pg_namespace n on n.oid=c.connamespace where n.nspname='public'"
[[ $(src_sql "$INDEX_SQL") == $(new_sql "$INDEX_SQL") ]] || { echo "index counts differ"; false; }
[[ $(src_sql "$CON_SQL") == $(new_sql "$CON_SQL") ]] || { echo "constraint counts differ"; false; }
log "$(wc -l <"$WORK/counts.new") tables, every row count, index and constraint matches"
new_sql "analyze" >/dev/null

# --- 5. Switch -------------------------------------------------------------------------
PHASE=switched
python3 - "$ENV_DIR" "$NEW_HOST" "$NEW_USER" "$NEW_PASSWORD" <<'PY'
import pathlib, sys
from urllib.parse import urlsplit, urlunsplit, quote
env_dir, host, user, password = sys.argv[1:5]
keys = ("LILOS_DATABASE_URL", "LILOS_MIGRATION_DATABASE_URL")
for path in sorted(pathlib.Path(env_dir).glob("*.env")):
    lines, changed = [], 0
    for line in path.read_text().splitlines():
        key, sep, value = line.partition("=")
        if sep and key.strip() in keys:
            quote_char = value[0] if value[:1] in "\"'" else ""
            raw = value.strip("\"'")
            u = urlsplit(raw)
            netloc = f"{quote(user, safe='')}:{quote(password, safe='')}@{host}:5432"
            value = quote_char + urlunsplit((u.scheme, netloc, "/postgres", u.query, "")) + quote_char
            line, changed = f"{key}={value}", changed + 1
        lines.append(line)
    if changed:
        path.write_text("\n".join(lines) + "\n")
        print(f"  {path.name}: {changed} database URL(s) switched")
PY
log "starting release $RELEASE on the new database"
compose up --detach --no-build --force-recreate "${SERVICES[@]}"

# --- 6. Ready --------------------------------------------------------------------------
for _ in $(seq 1 60); do
    if curl -fsS --max-time 8 http://127.0.0.1:10000/health/ready >/dev/null 2>&1; then
        trap - ERR
        PHASE=finished
        log "API ready on the new database"
        compose ps
        log "DONE. The old database was only read; keep it until you have checked the console."
        exit 0
    fi
    sleep 5
done
echo "the API did not become ready within 5 minutes"
false
