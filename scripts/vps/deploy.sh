#!/usr/bin/env bash
# Deploy one commit of lilos-platform on the production VPS. Runs as lilos-deploy.
#
#   deploy.sh <40-character commit SHA>
#
# Manual use only (the GitHub Actions entry point clears both):
#   ALLOW_UNMERGED=1  deploy a commit that is not on origin/main
#   ROLLBACK=1        return to a release whose images are still retained;
#                     nothing is built and no migrations run
#
# A failed build or migration leaves the running stack untouched. A release that does
# not become stable is replaced by the previous release from its retained images.
# Migrations are never reversed.
set -Eeuo pipefail

LILOS_ROOT=${LILOS_ROOT:-/opt/lilos}
APP_DIR=$LILOS_ROOT/app
ENV_DIR=$LILOS_ROOT/env
STATE_DIR=$LILOS_ROOT/state
COMPOSE_FILE=$APP_DIR/infrastructure/vps/compose.yaml

KEEP_RELEASES=3
HEALTH_TIMEOUT_SECONDS=${HEALTH_TIMEOUT_SECONDS:-420}
STABLE_SECONDS=${STABLE_SECONDS:-60}
POLL_SECONDS=${POLL_SECONDS:-5}
LOCK_WAIT_SECONDS=${LOCK_WAIT_SECONDS:-1800}

HEALTHCHECKED_SERVICES=(lilos-api lilos-hermes)
BACKGROUND_SERVICES=(lilos-worker lilos-scheduler)
SERVICES=("${HEALTHCHECKED_SERVICES[@]}" "${BACKGROUND_SERVICES[@]}")
IMAGES=(lilos-backend lilos-hermes)

TARGET=""
PREVIOUS=""
ORIGINAL_HEAD=""
# idle -> preparing (nothing running has changed) -> switching -> done
PHASE=idle
BASELINE=""

log() { printf '%s deploy: %s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$*"; }
die() {
    log "error: $*"
    exit 1
}

compose() { docker compose -f "$COMPOSE_FILE" "$@"; }

use_release() {
    git -C "$APP_DIR" checkout --quiet --force --detach "$1"
    export LILOS_RELEASE=$1
}

images_exist() {
    local image
    for image in "${IMAGES[@]}"; do
        docker image inspect "$image:$1" >/dev/null 2>&1 || return 1
    done
}

container_id() { compose ps --all --quiet "$1" 2>/dev/null | head -n 1; }

# "<status> <health> <restart count> <started at>"
container_state() {
    docker inspect --format \
        '{{.State.Status}} {{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}} {{.RestartCount}} {{.State.StartedAt}}' \
        "$1" 2>/dev/null
}

# Restart counts before `up`, so an untouched container's old restarts are not blamed
# on this release while a new container's first restart is.
record_baseline() {
    local service id state status health restarts started
    BASELINE=""
    for service in "${SERVICES[@]}"; do
        id=$(container_id "$service")
        [[ -n $id ]] || continue
        state=$(container_state "$id") || continue
        read -r status health restarts started <<<"$state"
        BASELINE+="$id=$restarts"$'\n'
    done
}

baseline_restarts() {
    local line
    while IFS= read -r line; do
        if [[ ${line%%=*} == "$1" ]]; then
            echo "${line#*=}"
            return
        fi
    done <<<"$BASELINE"
    echo 0
}

# Succeeds once api and hermes are healthy, worker and scheduler are running, and no
# container has restarted or been replaced for STABLE_SECONDS. HEALTH_TIMEOUT_SECONDS
# bounds how long that takes to start; a watch already under way is allowed to finish.
wait_until_stable() {
    local deadline=$((SECONDS + HEALTH_TIMEOUT_SECONDS))
    local stable_since="" previous_signature="" signature ready waiting
    local service id state status health restarts started
    while true; do
        signature=""
        ready=1
        waiting=""
        for service in "${SERVICES[@]}"; do
            id=$(container_id "$service")
            state=""
            [[ -n $id ]] && state=$(container_state "$id")
            if [[ -z $state ]]; then
                ready=0
                waiting+=" $service(no container)"
                continue
            fi
            read -r status health restarts started <<<"$state"
            if ((restarts > $(baseline_restarts "$id"))); then
                log "$service restarted (restart count $restarts)"
                return 1
            fi
            signature+="$id@$started;"
            if [[ $status != running ]]; then
                ready=0
                waiting+=" $service($status)"
            elif [[ " ${HEALTHCHECKED_SERVICES[*]} " == *" $service "* && $health != healthy ]]; then
                ready=0
                waiting+=" $service($health)"
            fi
        done

        if ((ready)); then
            if [[ -z $stable_since || $signature != "$previous_signature" ]]; then
                if [[ -n $stable_since ]] && ((SECONDS >= deadline)); then
                    log "containers were still being replaced after ${HEALTH_TIMEOUT_SECONDS}s"
                    return 1
                fi
                stable_since=$SECONDS
                previous_signature=$signature
                log "all services up; watching for ${STABLE_SECONDS}s"
            elif ((SECONDS - stable_since >= STABLE_SECONDS)); then
                return 0
            fi
        else
            stable_since=""
        fi

        if [[ -z $stable_since ]] && ((SECONDS >= deadline)); then
            log "not up after ${HEALTH_TIMEOUT_SECONDS}s:$waiting"
            return 1
        fi
        sleep "$POLL_SECONDS"
    done
}

# Container logs stay on the host; they are not echoed into CI output.
capture_failure_logs() {
    local file=$STATE_DIR/failed-$TARGET.log
    (
        umask 077
        compose ps --all >"$file" 2>&1 || true
        compose logs --no-color --tail 200 >>"$file" 2>&1 || true
    )
    log "container status and recent logs saved to $file"
}

restore_previous_release() {
    capture_failure_logs
    if [[ -z $PREVIOUS ]]; then
        log "there is no previous release; stopping the failed containers"
        compose stop || log "error: could not stop the failed containers"
        return
    fi
    log "restoring previous release $PREVIOUS"
    if ! use_release "$PREVIOUS" || ! images_exist "$PREVIOUS"; then
        log "error: the previous release cannot be restored; manual action is required"
        return
    fi
    record_baseline
    if compose up --detach --no-build --remove-orphans && wait_until_stable; then
        log "previous release $PREVIOUS is running again"
    else
        log "error: previous release $PREVIOUS did not become stable; manual action is required"
    fi
}

on_exit() {
    local status=$?
    trap - EXIT
    set +e
    case $PHASE in
        preparing)
            if [[ -n $ORIGINAL_HEAD ]]; then
                git -C "$APP_DIR" checkout --quiet --force --detach "$ORIGINAL_HEAD"
            fi
            log "failed before switching releases; the running stack was not changed"
            ;;
        switching)
            log "release $TARGET failed"
            restore_previous_release
            ((status == 0)) && status=1
            ;;
    esac
    exit "$status"
}

# Newest first, one line per distinct release, at most KEEP_RELEASES.
retained_releases() {
    awk -v keep="$KEEP_RELEASES" '
        { release[NR] = $2 }
        END {
            for (i = NR; i > 0 && count < keep; i--)
                if (!seen[release[i]]++) { print release[i]; count++ }
        }' "$STATE_DIR/history"
}

# Removes only LILOs release tags. Other images on this host are never pruned.
prune_old_images() {
    local keep image tag
    keep=$(retained_releases)
    for image in "${IMAGES[@]}"; do
        while IFS= read -r tag; do
            [[ $tag =~ ^[0-9a-f]{40}$ ]] || continue
            grep -qx "$tag" <<<"$keep" && continue
            log "removing old image $image:$tag"
            docker image rm "$image:$tag" >/dev/null || log "warning: could not remove $image:$tag"
        done < <(docker image ls --format '{{.Tag}}' "$image")
    done
}

record_success() {
    local action=$1
    printf '%s\n' "$TARGET" >"$STATE_DIR/current.tmp"
    mv "$STATE_DIR/current.tmp" "$STATE_DIR/current"
    printf '%s %s %s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$TARGET" "$action" >>"$STATE_DIR/history"
}

main() {
    [[ $# -eq 1 ]] || die "usage: deploy.sh <40-character commit SHA>"
    TARGET=$1
    [[ $TARGET =~ ^[0-9a-f]{40}$ ]] || die "expected a 40-character lowercase commit SHA"
    local rollback=${ROLLBACK:-0} service

    # Compose stats the working directory. A manual `sudo -u lilos-deploy` keeps the
    # caller's directory, which this user may not be able to read.
    cd "$APP_DIR" || die "cannot enter $APP_DIR"

    # Keep deploying if the SSH session drops, and keep a copy of the output here.
    trap '' HUP PIPE
    exec > >(tee -a "$STATE_DIR/deploy.log") 2>&1

    exec 9>"$STATE_DIR/deploy.lock"
    flock -w "$LOCK_WAIT_SECONDS" 9 || die "another deployment still holds the lock"
    trap on_exit EXIT
    trap 'exit 130' INT
    trap 'exit 143' TERM

    for service in api worker scheduler hermes; do
        [[ -r $ENV_DIR/$service.env && -s $ENV_DIR/$service.env ]] ||
            die "$ENV_DIR/$service.env is missing, empty or unreadable"
    done

    if [[ -f $STATE_DIR/current ]]; then
        PREVIOUS=$(<"$STATE_DIR/current")
    fi

    git -C "$APP_DIR" fetch --quiet --prune origin
    git -C "$APP_DIR" cat-file -e "$TARGET^{commit}" 2>/dev/null ||
        die "commit $TARGET was not found after fetching origin"

    if [[ $rollback != 1 ]]; then
        if ! git -C "$APP_DIR" merge-base --is-ancestor "$TARGET" origin/main; then
            [[ ${ALLOW_UNMERGED:-0} == 1 ]] ||
                die "commit $TARGET is not on origin/main (manual override: ALLOW_UNMERGED=1)"
            log "warning: deploying a commit that is not on origin/main (ALLOW_UNMERGED=1)"
        fi
        # CI runs can finish out of order. An older commit must not replace a newer one.
        if [[ -n $PREVIOUS && $TARGET != "$PREVIOUS" ]] &&
            git -C "$APP_DIR" merge-base --is-ancestor "$TARGET" "$PREVIOUS" 2>/dev/null; then
            log "skipping $TARGET: the running release $PREVIOUS already contains it"
            return 0
        fi
    elif ! images_exist "$TARGET"; then
        die "no retained images for $TARGET; revert on main instead"
    fi

    ORIGINAL_HEAD=$(git -C "$APP_DIR" rev-parse HEAD)
    PHASE=preparing
    use_release "$TARGET"
    compose config --quiet

    if [[ $rollback != 1 ]]; then
        log "building images for $TARGET"
        compose build </dev/null
        log "running migrations and catalog seeds"
        compose --profile ops run --rm -T lilos-migrate </dev/null ||
            die "migration failed"
    fi

    log "starting release $TARGET"
    record_baseline
    PHASE=switching
    compose up --detach --no-build --remove-orphans </dev/null
    wait_until_stable || die "release $TARGET did not become stable"
    PHASE="done"

    if [[ $rollback == 1 ]]; then
        record_success rollback
    else
        record_success deployed
    fi
    prune_old_images
    compose ps
    log "release $TARGET is live"
}

# The checkout rewrites this file mid-run; bash has already parsed all of main.
main "$@"
exit
