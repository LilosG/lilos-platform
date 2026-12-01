#!/usr/bin/env bash
# Install or update the LILOs API nginx site. Run as root on the VPS; safe to re-run.
#
#   sudo bash install_nginx_site.sh [git ref in /opt/lilos/app, default origin/main]
#
# Touches only its own site file and certificate. Any nginx test failure restores the
# previous state before exiting.
set -Eeuo pipefail

REF=${1:-origin/main}
DOMAIN=api.trylilosgrowth.com
APP_DIR=/opt/lilos/app
# Sorts after the existing sites so it never becomes nginx's default server.
SITE=/etc/nginx/sites-available/lilos-platform-api
LINK=/etc/nginx/sites-enabled/lilos-platform-api

[[ $EUID -eq 0 ]] || { echo "error: run as root" >&2; exit 1; }

work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT

from_repo() {
    runuser -u lilos-deploy -- git -C "$APP_DIR" show "$REF:infrastructure/vps/nginx/$1" >"$work/$1"
}

# Install one version of the site, keeping nginx valid whatever happens.
apply() {
    local source=$1 had_site=0
    if [[ -f $SITE ]]; then
        had_site=1
        cp -p "$SITE" "$work/previous"
    fi
    install -o root -g root -m 0644 "$source" "$SITE"
    ln -sfn "$SITE" "$LINK"
    if ! nginx -t; then
        if ((had_site)); then
            install -o root -g root -m 0644 "$work/previous" "$SITE"
        else
            rm -f "$LINK" "$SITE"
        fi
        nginx -t
        echo "error: nginx rejected the new site; the previous state was restored" >&2
        exit 1
    fi
    systemctl reload nginx
}

from_repo "$DOMAIN.conf"
nginx -t

if [[ ! -f /etc/letsencrypt/live/$DOMAIN/fullchain.pem ]]; then
    command -v certbot >/dev/null || { apt-get update && apt-get install -y certbot python3-certbot-nginx; }
    from_repo "$DOMAIN.bootstrap.conf"
    apply "$work/$DOMAIN.bootstrap.conf"
    certbot --nginx -d "$DOMAIN" --redirect --non-interactive
fi

apply "$work/$DOMAIN.conf"
echo "nginx site for $DOMAIN installed from $REF"
