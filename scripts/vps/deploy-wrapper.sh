#!/bin/bash
# Installed root-owned as /opt/lilos/bin/deploy and forced on the CI deploy key:
#   restrict,command="/opt/lilos/bin/deploy" ssh-ed25519 ...
#
# The only input is the commit SHA the SSH client asked for. This script confirms the
# commit is on origin/main before running that commit's deploy.sh, so the CI key can
# never run code from an unmerged branch.
set -Eeuo pipefail

LILOS_ROOT=${LILOS_ROOT:-/opt/lilos}
APP_DIR=$LILOS_ROOT/app

# Manual overrides are never available through this entry point.
unset ALLOW_UNMERGED ROLLBACK

refuse() {
    echo "deploy refused: $*" >&2
    exit 64
}

sha=${SSH_ORIGINAL_COMMAND:-}
[[ $sha =~ ^[0-9a-f]{40}$ ]] || refuse "expected a 40-character lowercase commit SHA"

git -C "$APP_DIR" fetch --quiet --prune origin
git -C "$APP_DIR" merge-base --is-ancestor "$sha" origin/main 2>/dev/null ||
    refuse "commit $sha is not on origin/main"
script=$(git -C "$APP_DIR" show "$sha:scripts/vps/deploy.sh") ||
    refuse "commit $sha has no deploy script"

exec bash -c "$script" deploy.sh "$sha"
