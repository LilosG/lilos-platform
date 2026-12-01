# Production Deployment Runbook

The LILOs backend runs on one Hetzner VPS (Ubuntu 24.04) with Docker Compose. Data is in
Supabase; the VPS holds no application data. The console and web front ends deploy on Vercel.
The VPS also runs other applications. Never restart the Docker daemon for a LILOs change,
and never run `docker system prune` or `docker image prune` there.

## Layout

| Piece | Where |
|---|---|
| Public API | `https://api.trylilosgrowth.com` → nginx → `127.0.0.1:10000` (DNS-only A record, not proxied) |
| Compose stack | `infrastructure/vps/compose.yaml`, project `lilos`: `lilos-api`, `lilos-worker`, `lilos-scheduler`, `lilos-hermes`, and the one-off `lilos-migrate` |
| nginx site | `/etc/nginx/sites-available/lilos-platform-api`, copied from `infrastructure/vps/nginx/` |
| Checkout | `/opt/lilos/app` (owned by `lilos-deploy`, read-only GitHub deploy key) |
| Environment | `/opt/lilos/env/{api,worker,scheduler,hermes}.env`, `root:lilos-deploy`, mode `0640` |
| Release state | `/opt/lilos/state/`: `current`, `history`, `deploy.log`, `failed-<sha>.log` |
| CI entry point | `/opt/lilos/bin/deploy` (root-owned, forced command on the CI SSH key) |

Only `lilos-api` publishes a port, and only on loopback. Docker publishes ports ahead of
the host firewall, so never change it to a bare `10000:10000`. Hermes is reachable only as
`lilos-hermes:8642` on the private Compose network. Uvicorn trusts `X-Forwarded-*` only
from that network's gateway, which is how nginx reaches the container.

## Deploy

Merging to `main` deploys. After the `CI` workflow succeeds for that push, the
`Deploy production` workflow connects as `lilos-deploy` and sends the commit SHA.
`scripts/vps/deploy.sh` from that commit then:

1. takes a lock and refuses a commit that is not on `origin/main`;
2. skips a commit the running release already contains (CI runs can finish out of order);
3. builds `lilos-backend:<sha>` and `lilos-hermes:<sha>`;
4. runs `lilos-migrate` (`scripts/predeploy.sh`: Alembic upgrade, then the idempotent
   catalog seeds). If the build or migration fails, the running stack is not changed;
5. starts the release and waits for the API and Hermes to be healthy and the worker and
   scheduler to run for 60 seconds without a restart. Otherwise it restores the previous
   release from its retained images and fails;
6. records the release and keeps images for the last three.

Migrations run while the previous release is still serving, and are never reversed. Keep
each migration compatible with the release before it (expand first, contract later).

Manual deploy of a specific commit, on the VPS:

```sh
sudo -u lilos-deploy /opt/lilos/app/scripts/vps/deploy.sh <40-character sha>
```

`ALLOW_UNMERGED=1` permits a commit that is not on `main`. Use it only for a reviewed
pull-request head, such as the first deployment. Set it with
`sudo -u lilos-deploy env ALLOW_UNMERGED=1 ...`. The CI key cannot set it.

The script run manually is the one in the current checkout.

## Rollback

Preferred: revert the change on `main` and let it deploy. That also keeps `main` and
production the same.

Immediate rollback to a retained release (no build, no migrations):

```sh
sudo cat /opt/lilos/state/history
sudo -u lilos-deploy env ROLLBACK=1 /opt/lilos/app/scripts/vps/deploy.sh <retained sha>
```

The next successful merge to `main` deploys over a rollback. The database is not rolled
back; if the older code cannot run against the newer schema, fix forward instead.

## Verify

```sh
curl -fsS https://api.trylilosgrowth.com/health/ready
sudo docker compose -p lilos ps
sudo cat /opt/lilos/state/current
sudo docker compose -p lilos logs --since 10m lilos-worker lilos-scheduler
sudo docker compose -p lilos logs lilos-hermes | grep lilos-hermes
```

The worker and scheduler write a heartbeat row every 15 seconds (`service_heartbeats`,
instance keys `lilos-worker-vps:<slot>` and `lilos-scheduler-vps`) and log
`process.started`. A database outage is logged as `*.database.unavailable` and retried.
Hermes logs the governed model route and `Bootstrap complete` on each start.

## Logs

```sh
sudo docker compose -p lilos logs -f --tail 200 lilos-api   # or -worker, -scheduler, -hermes
sudo tail -n 200 /opt/lilos/state/deploy.log
sudo cat /opt/lilos/state/failed-<sha>.log                  # saved when a release fails
sudo tail -n 100 /var/log/nginx/error.log
```

Container logs rotate at 20 MB with five files each. Recreating a container (a deploy)
discards its earlier logs. Failure logs are mode `0600`; read them with `sudo`.

## Restart

```sh
sudo docker compose -p lilos restart lilos-api              # same configuration
```

Containers use `restart: unless-stopped`, so they return after a host reboot. The worker
is allowed 300 seconds to finish on stop, the API 30, the scheduler 60, Hermes 30. A job
interrupted beyond that is reclaimed when its database lease expires; do not edit claims.

## Environment values

Edit with `sudoedit /opt/lilos/env/<service>.env` and keep owner `root:lilos-deploy`, mode
`0640`. Never copy values into the repository, tickets or chat. Use one `NAME="value"` per
line; inside the quotes write `\\` for a backslash, `\"` for a quote, `\$` for a dollar
sign and `\n` for a newline. Compose substitutes unescaped `$`.

`restart` does **not** re-read env files. Recreate the changed containers from the current
release:

```sh
sudo -u lilos-deploy env ROLLBACK=1 /opt/lilos/app/scripts/vps/deploy.sh "$(sudo cat /opt/lilos/state/current)"
```

Compose sets `LILOS_RELEASE` and `LILOS_INSTANCE_ID` (plus `HERMES_HOME` for Hermes and
`FORWARDED_ALLOW_IPS` for the API); do not put them in env files. Shared secrets must
match across files: `LILOS_OPENROUTER_API_KEY` = Hermes `OPENROUTER_API_KEY`,
`LILOS_HERMES_API_KEY` = `API_SERVER_KEY`, `LILOS_HERMES_TOOL_API_KEY` =
`LILOS_TOOL_API_KEY`, and `LILOS_HERMES_RUNTIME_RELEASE` = `HERMES_RUNTIME_VERSION`.
`LILOS_HERMES_BASE_URL` is `lilos-hermes:8642`; Hermes' `LILOS_TOOL_BASE_URL` is
`lilos-api:10000`. The scheduler holds no Hermes or OpenRouter secret, and only the API
holds `LILOS_HERMES_TOOL_API_KEY`.

### Governed non-secret settings

Model routing and spend limits are reviewed policy. Change them only deliberately.

| File | Setting | Value |
|---|---|---|
| api, worker, scheduler | `LILOS_ENV` | `production` |
| api, worker, scheduler | `LILOS_PROVIDER_WRITES_ENABLED` | `true` |
| api, worker, scheduler | `LILOS_INTERNAL_ADMIN_ROUTES_ENABLED` | `false` |
| api, worker, scheduler | `LILOS_AI_PROVIDER` | `hermes` |
| api, worker, scheduler | `LILOS_AI_DEFAULT_MODEL` | `deepseek/deepseek-v4-flash-0731` |
| api, worker, scheduler | `LILOS_AI_MAXIMUM_COST_MICROUNITS` | `200000` |
| hermes | `HERMES_RUNTIME_VERSION` | `v2026.8.19` (matches the pinned image) |
| hermes | `HERMES_INFERENCE_PROVIDER` / `HERMES_INFERENCE_MODEL` | `openrouter` / `deepseek/deepseek-v4-flash-0731` |
| hermes | `HERMES_AUXILIARY_MODEL` | `nvidia/nemotron-3-ultra-550b-a55b:free` |
| hermes | `HERMES_AUXILIARY_VISION_MODEL` | `nvidia/nemotron-3-nano-omni-30b-a3b-reasoning:free` |
| hermes | `HERMES_MAX_ITERATIONS` / `HERMES_YOLO_MODE` | `25` / `0` |

`LILOS_AI_TASK_MODEL_OVERRIDES` holds the per-task model map. The Hermes bootstrap refuses
a non-`:free` auxiliary model.

## Operator scripts

Run inside the API container (see `scripts/README.md`):

```sh
sudo docker compose -p lilos exec lilos-api python -m scripts.<name> <args>
```

## Provisioning and nginx

Both are safe to re-run and take the git ref to install from (default `origin/main`):

```sh
ssh <vps> 'sudo bash -s -- origin/main' < scripts/vps/provision.sh
ssh <vps> 'sudo bash -s -- origin/main' < scripts/vps/install_nginx_site.sh
```

`provision.sh` merges Docker log-rotation defaults into `/etc/docker/daemon.json` without
restarting Docker; they apply to containers created after Docker next restarts. LILOs
containers get rotation from Compose. Re-run `provision.sh` when
`scripts/vps/deploy-wrapper.sh` changes, because deploys do not update the root-owned
entry point. Re-run the nginx script when the site file changes. certbot renews the
certificate; check with `sudo certbot renew --dry-run`.

The CI key in `/home/lilos-deploy/.ssh/authorized_keys` is prefixed
`restrict,command="/opt/lilos/bin/deploy"`. The workflow uses the repository secrets
`VPS_HOST`, `VPS_DEPLOY_SSH_KEY` and `VPS_KNOWN_HOSTS`. To rotate the key, replace the
authorized line and the secret together.
