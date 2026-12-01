#!/usr/bin/env bash
# Prepare the VPS for LILOs deployments. Run as root; safe to re-run.
#
#   ssh <vps> 'sudo bash -s -- <git ref>' < scripts/vps/provision.sh
#
# The ref (default origin/main) selects which commit supplies /opt/lilos/bin/deploy.
# The first run stops with exit code 3 after printing a deploy key to register as a
# read-only key on the repository; run it again afterwards.
#
# Never restarts Docker: other containers on this host must keep running.
set -Eeuo pipefail

REF=${1:-origin/main}
REPOSITORY=git@github.com:LilosG/lilos-platform.git
ROOT=/opt/lilos
APP_DIR=$ROOT/app
USER_NAME=lilos-deploy
USER_HOME=/home/lilos-deploy

[[ $EUID -eq 0 ]] || { echo "error: run as root" >&2; exit 1; }

as_deploy() { runuser -u "$USER_NAME" -- env HOME="$USER_HOME" "$@"; }

work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT

echo "== Docker"
if command -v docker >/dev/null && docker compose version >/dev/null 2>&1; then
    echo "present: $(docker --version); $(docker compose version)"
else
    apt-get update
    apt-get install -y ca-certificates curl
    install -m 0755 -d /etc/apt/keyrings
    curl -fsSL https://download.docker.com/linux/ubuntu/gpg -o /etc/apt/keyrings/docker.asc
    chmod a+r /etc/apt/keyrings/docker.asc
    # shellcheck disable=SC1091
    . /etc/os-release
    echo "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/docker.asc] https://download.docker.com/linux/ubuntu $VERSION_CODENAME stable" \
        >/etc/apt/sources.list.d/docker.list
    apt-get update
    apt-get install -y docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin
fi

echo "== Docker log rotation defaults (take effect at Docker's next restart)"
python3 - "$work/daemon.json" <<'PY'
import json
import pathlib
import sys

path = pathlib.Path("/etc/docker/daemon.json")
config = json.loads(path.read_text()) if path.exists() and path.read_text().strip() else {}
# Merge only: an existing choice always wins.
if config.setdefault("log-driver", "json-file") == "json-file":
    options = config.setdefault("log-opts", {})
    options.setdefault("max-size", "20m")
    options.setdefault("max-file", "5")
pathlib.Path(sys.argv[1]).write_text(json.dumps(config, indent=2) + "\n")
PY
dockerd --validate --config-file "$work/daemon.json"
if cmp -s "$work/daemon.json" /etc/docker/daemon.json; then
    echo "unchanged"
else
    if [[ -f /etc/docker/daemon.json ]]; then
        cp -p /etc/docker/daemon.json "/etc/docker/daemon.json.bak-$(date -u +%Y%m%dT%H%M%SZ)"
    fi
    install -D -o root -g root -m 0644 "$work/daemon.json" /etc/docker/daemon.json
    echo "written; Docker was not restarted"
fi

echo "== User"
if ! id "$USER_NAME" >/dev/null 2>&1; then
    useradd --system --user-group --create-home --home-dir "$USER_HOME" --shell /bin/bash "$USER_NAME"
fi
passwd --lock "$USER_NAME" >/dev/null
usermod --append --groups docker "$USER_NAME"
install -d -o "$USER_NAME" -g "$USER_NAME" -m 0700 "$USER_HOME/.ssh"

echo "== Directories"
install -d -o root -g root -m 0755 "$ROOT" "$ROOT/bin"
install -d -o "$USER_NAME" -g "$USER_NAME" -m 0750 "$APP_DIR" "$ROOT/state"
install -d -o root -g "$USER_NAME" -m 0750 "$ROOT/env"

echo "== GitHub read-only deploy key"
key=$USER_HOME/.ssh/github_deploy
if [[ ! -f $key ]]; then
    as_deploy ssh-keygen -q -t ed25519 -N "" -C vps-lilos-deploy -f "$key"
fi
# GitHub's host keys, from its API over authenticated TLS rather than ssh-keyscan.
curl -fsS https://api.github.com/meta |
    python3 -c 'import json, sys; print("\n".join(f"github.com {k}" for k in json.load(sys.stdin)["ssh_keys"]))' \
        >"$work/known_hosts"
[[ -s $work/known_hosts ]]
install -o "$USER_NAME" -g "$USER_NAME" -m 0644 "$work/known_hosts" "$USER_HOME/.ssh/known_hosts"
cat >"$work/ssh_config" <<CONFIG
Host github.com
    IdentityFile $key
    IdentitiesOnly yes
    StrictHostKeyChecking yes
CONFIG
install -o "$USER_NAME" -g "$USER_NAME" -m 0600 "$work/ssh_config" "$USER_HOME/.ssh/config"

echo "== Repository"
if [[ ! -d $APP_DIR/.git ]]; then
    if ! as_deploy git clone --quiet "$REPOSITORY" "$APP_DIR"; then
        echo "Register this read-only deploy key on the repository, then run this again:"
        cat "$key.pub"
        exit 3
    fi
fi
as_deploy git -C "$APP_DIR" fetch --quiet --prune origin

echo "== Deploy entry point from $REF"
as_deploy git -C "$APP_DIR" show "$REF:scripts/vps/deploy-wrapper.sh" >"$work/deploy"
bash -n "$work/deploy"
install -o root -g root -m 0755 "$work/deploy" "$ROOT/bin/deploy"

echo "== Done"
