# KALKI production runbook

Verified against the live VPS on 2026-12-23 (UTC). Every section names the file or command
that re-checks the claim. When this document and a config comment disagree, the config on
disk wins; known drift is listed in section 9.

## 0. Access and host facts

- Host: VPS `vps-fl2c` (hostname from the cloudflared journal). Private NIC
  `10.10.10.76/24` on eth1; the public IPv4 `162.19.81.122` is provider NAT
  (`ip -4 addr show` shows no public address on the box).
- SSH: port `20073` (`/etc/ssh/sshd_config.d/10-siddhi-edge.conf`), root login:
  `ssh -p 20073 root@162.19.81.122`. Operator access only.
- Resources: 6144 MB RAM, 256 MB swap (fully used), about 59 GB disk
  (`free -m`; the compose header records 83% disk use, ~10 GB free).
- No host firewall manager is active (see ADR-008 in `docs/ARCHITECTURE_DECISIONS.md`).
- Repo: `/opt/kalki`, branch `kalki-os`,
  remote `https://github.com/kalkitechnologieski-art/apollo.git`.
  The working tree is DIRTY (89 modified/untracked entries on 2026-12-23). Never
  `git checkout`, `git reset` or `git stash` on this host.
- Compose project: `kalki-os`; stack file `/opt/kalki/compose/docker-compose.yml`,
  environment `/opt/kalki/compose/.env`.

## 1. Topology

There are two independent request paths. They do not share the same ingress.

### 1.1 Console path (serves the product)

```
browser
  -> https://astradesk.kalki-intelligence.in   (Cloudflare-proxied, Vercel origin)
  -> Next.js console (Vercel)                  web/
  -> same-origin /api/v1 route handlers        web/app/api/v1/**
  -> https://gateway.kalki-intelligence.in     (Cloudflare-proxied)
  -> named tunnel "kalki-gateway"              kalki-gateway-tunnel.service
  -> http://127.0.0.1:8000                     FastAPI (kalki-api, uvicorn :8080)
```

Evidence:

- Console is on Vercel behind Cloudflare:
  `curl -sI https://astradesk.kalki-intelligence.in` returns `server: cloudflare`,
  `x-vercel-id`, `x-vercel-cache`, `x-nextjs-*` headers. `CONTRACT.md` line 30 says
  `web/ Next.js 16 console (Vercel, Node 22, TS 5.8)`.
- Console proxy: `web/lib/gateway-proxy.ts` (target `https://gateway.kalki-intelligence.in`
  unless `KALKI_API_PROXY_ORIGIN` is set, and a `*.trycloudflare.com` value is refused).
  Route handlers: `web/app/api/v1/[[...path]]/route.ts` (Node runtime, `maxDuration = 60`),
  `web/app/api/v1/stream/route.ts`, `web/app/api/v1/stream/map/route.ts` and
  `web/app/api/v1/leads/export/route.ts` (Edge runtime).
- `gateway.kalki-intelligence.in` resolves to Cloudflare edge addresses
  `188.114.96.2` / `188.114.97.2` (`dig +short A gateway.kalki-intelligence.in`).
- Named tunnel: `kalki-gateway-tunnel.service` with
  `TUNNEL_ID=06c3dccc-0077-43a5-bff4-728273819f85` in `/etc/kalki/gateway-tunnel.env`
  (the token itself is secret and is not reproduced here).
- Tunnel ingress origin is the API directly, not Caddy. cloudflared log lines show
  `ingressRule=0 originService=http://127.0.0.1:8000`
  (`journalctl -u kalki-gateway-tunnel -o cat | grep originService`).
- End to end: `curl -s -D - https://gateway.kalki-intelligence.in/api/v1/ops/health`
  returns `HTTP/2 200`, `server: cloudflare`, 431-byte JSON body.

### 1.2 Direct API origin path

`api.kalki-intelligence.in` is DNS-only (A record `162.19.81.122`, no Cloudflare proxy).
The intended chain is:

```
client
  -> provider edge :80 / :443
  -> host nginx :80 (stream SNI mux)          /etc/nginx/stream.conf
  -> 127.0.0.1:8444 (Caddy, internal TLS)     kalki-caddy
  -> kalki-api:8080                          FastAPI
```

Caddy listens on host `443` and `127.0.0.1:8444` for the same site
(`{$KALKI_API_HOST}:443, {$KALKI_API_HOST}:8444` in `/opt/kalki/compose/Caddyfile`).

The nginx mux maps TLS ClientHello SNI `api.kalki-intelligence.in` to `127.0.0.1:8444`
and everything else to `127.0.0.1:8081` (plain-HTTP vhosts for kalki-api, n8n, setu,
siddhi). It peeks at SNI only; it does not terminate TLS.

Verified from the box:

- `curl -sk --resolve api.kalki-intelligence.in:8444:127.0.0.1 https://api.kalki-intelligence.in:8444/api/v1/ops/health` -> 200
- same against `127.0.0.1:443` -> 200
- `nginx -T` contains the stream block shown above.

### 1.3 Inbound reachability as measured (2026-12-23)

TCP reachability from an external host to `162.19.81.122`:

| port | TCP connect | what answered | reaches this box? |
|------|-------------|---------------|-------------------|
| 20073 | open | sshd (this session) | yes |
| 80 | open | generic Caddy `308` redirect for any Host | no |
| 443 | open | TLS `alert internal_error`, no certificate | no |
| 8080 | open | Fastify app, not kalki-api | no |
| 8000, 8081, 8444, 20128, 3100, 3211, 8082, 8090 | closed | - | - |

Why :80 and :443 are marked "no":

- `:80` returns `HTTP/1.1 308 Permanent Redirect` with `Server: Caddy` for every Host,
  including `Host: api.kalki-intelligence.in` on `/.well-known/acme-challenge/...`.
  The box's own Caddy `:80` answers `404` for that Host and path (its configured
  `:80` site), host nginx `:80` also answers `404`, and `/var/log/nginx/access.log`
  shows none of the external probes. So public :80 is answered before it reaches the box.
- `:443` completes TCP but the TLS handshake ends with
  `tlsv1 alert internal error` (alert 80) and `no peer certificate available`, even
  when connecting from the box to its own public IP. The box's Caddy would present
  the `api.kalki-intelligence.in` certificate. So :443 is intercepted.

Re-check :80 with:
`curl -sI -H 'Host: api.kalki-intelligence.in' http://162.19.81.122/.well-known/acme-challenge/probe`
(308 = intercepted; 404 with `Server: nginx` = reaches the box).

This contradicts the assumption that public :80 reaches the box. Public :443 being
intercepted is confirmed. Do not depend on inbound 80/443: the named tunnel is the supported ingress,
and it is outbound-only. Certificate renewal uses DNS-01, so it does not need port 80.

## 2. Services and ports

Compose stack (`/opt/kalki/compose/docker-compose.yml`, project `kalki-os`):

| service | container | image | host ports | notes |
|---------|-----------|-------|-----------|-------|
| caddy | kalki-caddy | caddy:2 | `443:443`, `127.0.0.1:8444:8444` | only public web listener; 80 and 2019 are not published; 64 MB limit |
| kalki-api | kalki-api | `kalki-api:${KALKI_IMAGE_TAG}` | `127.0.0.1:8000:8080` | healthcheck `/api/v1/ops/health`; 480 MB, 1.5 CPU |
| kalki-worker | kalki-worker | `kalki-worker:${KALKI_IMAGE_TAG}` | none | HEALTHCHECK runs `worker.settings.probe()`; 260 MB, 1.0 CPU |
| mariadb | kalki-mariadb | mariadb:11 | internal 3306 | 260 MB |
| redis | kalki-redis | redis:7-alpine | internal 6379 | 96 MB |
| searxng | searxng | searxng/searxng | `127.0.0.1:8888:8080` | 96 MB |
| espocrm | kalki-espocrm | per .env | internal | CRM |
| freellmapi | freellmapi | per .env | internal | 80 MB |
| sablier | sablier | per .env | internal | wake daemon |
| presenton | presenton | per .env | internal | wake profile |
| novnc-login | novnc-login | per .env | internal | wake profile |

Currently running (`cd /opt/kalki/compose && docker compose ps`, 2026-12-23 18:06 UTC):
`caddy`, `kalki-api`, `kalki-worker`, `mariadb`, `redis`. The other services are
defined but not running.

Host listeners (`ss -ltnp`): 22 sshd, 80/8081 nginx, 443/8444 docker-proxy (Caddy),
8000 docker-proxy (kalki-api), 8082/3211 siddhi-ai nginx, 8090 siddhi-voice, plus
loopback-only services (4180 AstraDesk gateway, 4173 AstraDesk web, 5678/5679 n8n,
3010 lead-engine API, 20128 OmniRoute, ...).

Legacy: container `kalki-tunnel` (cloudflare/cloudflared, created 2026-12-21T17:31Z,
restart `unless-stopped`, command `tunnel --no-autoupdate --url http://kalki-api:8080`,
no compose labels). It is a quick tunnel to the API container and is not managed by
the `kalki-os` compose project.

## 3. Deploy and rollback

### 3.1 Images and tag scheme

- Single source: `KALKI_IMAGE_TAG` in `/opt/kalki/compose/.env`
  (currently `2026.12.21-r1`). Both services use `kalki-<service>:${KALKI_IMAGE_TAG}`.
- Observed scheme: date-stamped release tags `YYYY.MM.DD-rN`; rollback snapshots are
  `pre-<change>-<YYYYMMDD>`, created by hand before a risky deploy.
- Images are built locally; nothing in compose references a registry, so tags exist
  only on this host. `docker images | grep kalki` lists them.

Rollback tags present on 2026-12-23:

| tag | api | worker | created (UTC) |
|-----|-----|--------|---------------|
| `pre-patch-20261223` | yes | yes | 2026-12-23 12:35 / 13:05 |
| `pre-inbox-20261223` | yes | - | 2026-12-23 14:25 |
| `pre-mfa-20261223` | yes | - | 2026-12-23 15:39 |
| `pre-agents-20261223` | - | yes | 2026-12-23 13:45 |

### 3.2 Deploy kalki-api / kalki-worker

```bash
cd /opt/kalki/compose
# 1. set the new KALKI_IMAGE_TAG in .env (and keep the old value for rollback)
docker compose build kalki-api kalki-worker
docker compose up -d kalki-api kalki-worker
docker compose ps
curl -s http://127.0.0.1:8000/api/v1/ops/health
curl -s https://gateway.kalki-intelligence.in/api/v1/ops/health
```

Always name the services. The compose header documents the memory-ceiling arithmetic and
explicitly says not to `docker compose up` the whole stack on this box.

### 3.3 Rollback

`KALKI_IMAGE_TAG` is shared by both services, so a tag must exist for both to roll both
back (`pre-patch-20261223` does today).

```bash
cd /opt/kalki/compose
# edit .env: KALKI_IMAGE_TAG=pre-patch-20261223
docker compose up -d --no-deps kalki-api kalki-worker
```

Single service: set the tag, `docker compose up -d --no-deps kalki-api`, then restore the
tag for the worker. Rollback does not pull anything; the images are local.

### 3.4 Web console (Vercel)

- `web/` is the Next.js console; `astradesk.kalki-intelligence.in` serves it from Vercel
  (verified by the `x-vercel-id` / `x-vercel-cache` response headers, behind Cloudflare).
- Deploy is `git push` to the GitHub remote; Vercel builds the project. The Vercel project
  settings (root directory, production branch) live in the Vercel dashboard and are not on
  this box, so they cannot be verified from here.
- Runtime configuration: `KALKI_API_PROXY_ORIGIN` (see `web/lib/gateway-proxy.ts`);
  default `https://gateway.kalki-intelligence.in`.
- `CONTRACT.md` section 1 lists `scripts/deploy.sh`, but no such file exists in
  `/opt/kalki/scripts/` as of 2026-12-23.

## 4. Health checks and supervision

### 4.1 KALKI health supervisor (systemd timer)

- `kalki-health.timer`: `OnCalendar=*:0/5`, `Persistent=true` -> `kalki-health.service`
  (oneshot) -> `/usr/local/bin/kalki-health.sh`.
- Probes every 5 minutes:
  1. `http://127.0.0.1:8000/api/v1/ops/health` must be 200.
  2. `http://127.0.0.1:4180/health/live` (AstraDesk gateway) must be 200.
  3. `docker exec kalki-worker python -c 'from worker import settings as s; print(s.probe().get("ok"))'`
     must print `True`.
- It only ever restarts `kalki-worker`, and only after 3 consecutive failed worker probes
  and at most once per 1800 s. It never touches databases or other containers.
- State: `/var/lib/kalki-health.streak`, `/var/lib/kalki-health.last-restart`.
  Log: `/var/log/kalki-health.log` (self-truncated to 2000 lines).
- Live example from the log: 17:50 `streak=1`, 17:55 `streak=2`, 18:00 `streak=3` ->
  `restarting kalki-worker after 3 failures`. The worker was healthy again afterwards
  (`probe` -> `{'redis': 'up', 'control': 'up', 'tick': '1s', 'ok': True, 'tick_stale': False}`).
  The probe's `tick` value is the age of the worker loop's last beat; `tick_stale: True`
  is what made it unhealthy before the restart.

### 4.2 Worker probe

`worker/Dockerfile` defines the container HEALTHCHECK
(`--interval=60s --timeout=8s --start-period=20s --retries=3`) calling
`worker.settings.probe()`. The compose file deliberately has no second healthcheck for the
worker: one probe, in one language, next to the code that writes it.

### 4.3 AstraDesk watchdog

- `astradesk-watchdog.service` runs `/opt/astradesk/watchdog/astradesk-watch.sh`
  (outside this repo; documented here because the KALKI supervisor also probes it).
- Loop every 30 s; 3 failures to trigger; 300 s cooldown; max 3 restarts per hour;
  restart targets are `astradesk-gateway`, `astradesk-web`, `astradesk-api` only -
  `astradesk-pg` is explicitly never a restart target.
- State/audit: `/opt/astradesk/watchdog/state.env`,
  `/opt/astradesk/watchdog/astradesk-watch.audit.log`.

## 5. Backups

### 5.1 AstraDesk local backup - cron 03:30

Crontab line (`crontab -l`):
`30 3 * * * /opt/astradesk/backup.sh >> /opt/astradesk/backups/backup.log 2>&1 # ASTRA-BACKUP`

- Script: `/opt/astradesk/backup.sh`. Writes `/opt/astradesk/backups/astradesk-<UTC>-<rand>/`
  with `database.dump`, `source.tar.gz`, `recovery-private.tar.gz` (includes `.env` and
  `gateway/`), `whatsapp-private.tar.gz`, `backup.status`, `manifest.sha256`; flock-guarded;
  retention `ASTRA_BACKUP_KEEP_DAYS` (default 7).
- Current state (2026-12-23): FAILING. The 2026-12-22 and 2026-12-23 03:30 runs logged
  `Error response from daemon: No such container: astradesk-pg` and
  `backup FAILED; no incomplete backup published`. Last scheduled success: 2026-12-21.
  A manual run succeeded at 2026-12-23 13:39 UTC
  (`/opt/astradesk/backups/astradesk-20261223T133909Z-7dG6eV`). The cron depends on
  `astradesk-pg` being up at 03:30.

### 5.2 R2 offsite backup - cron 04:15

Crontab line:
`15 4 * * * /opt/kalki/scripts/r2-offsite-backup.sh >> /var/log/kalki-r2-backup.log 2>&1`

- Script: `/opt/kalki/scripts/r2-offsite-backup.sh`.
  - Dumps every MariaDB database from `kalki-mariadb` (`mariadb-dump --single-transaction
    --quick --all-databases`) to `/opt/kalki/backups/offsite-staging/<stamp>/`.
  - Archives the newest `/opt/astradesk/backups/astradesk-*`.
  - `rclone copy` to `kalki-r2:kalki-r2-vault/backups/<stamp>`, then `rclone check`,
    then deletes objects older than 30 days and logs to syslog tag `kalki-r2-backup`.
- Credentials: `/etc/kalki/rclone.conf` (0600, remote `[kalki-r2]`). Never print it.
- Bucket `kalki-r2-vault` exists and is reachable:
  `rclone --config /etc/kalki/rclone.conf lsf kalki-r2:kalki-r2-vault --max-depth 1`
  returns `backups/`.
- `/var/log/kalki-r2-backup.log` does not exist yet - the cron was installed on 2026-12-23
  and has not run at 04:15 since. Note that it archives the latest AstraDesk backup, which
  is currently not being refreshed by the 03:30 job.
- The worker's own R2 archive lane is separate: `KALKI_R2_BUCKET` and `KALKI_R2_ENDPOINT`
  are empty in `compose/.env`, so `archive_monthly` degrades to a DuckDB-only write. The
  Cloudflare edge worker has an `ARCHIVE` R2 binding to `kalki-r2-vault`
  (`edge/wrangler.jsonc`).

## 6. Certificates and TLS

- Certificates: `/opt/kalki/compose/certs/fullchain.pem` and `privkey.pem`,
  mounted read-only into Caddy at `/certs`.
- Subject `CN = api.kalki-intelligence.in`, SAN `DNS:api.kalki-intelligence.in`,
  issuer `Let's Encrypt YE2`, valid `2026-12-23 11:24:20` to `2027-03-23 11:24:19` GMT.
  Re-check: `openssl x509 -in /opt/kalki/compose/certs/fullchain.pem -noout -subject -issuer -dates`.
- Issued and renewed by acme.sh on the host (`/root/.acme.sh`, cron
  `28 2,8,14,20 * * * /root/.acme.sh/acme.sh --cron ...`). The domain config shows
  `Le_Webroot='dns'` (Cloudflare DNS-01, token in `compose/.env` as `KALKI_CF_DNS_API_TOKEN`),
  install paths for fullchain/privkey, and a reload command that decodes to
  `docker restart kalki-caddy`. Next renewal: 2027-02-20.
- Caddy never runs ACME itself: the Caddyfile uses `tls /certs/fullchain.pem /certs/privkey.pem`.
- Caddy config: `/opt/kalki/compose/Caddyfile` -> `/etc/caddy/Caddyfile` (read-only).
- Drift: the Caddyfile comments describe an HTTP-01 webroot flow, but acme.sh is configured
  for DNS-01. The webroot mounts (`acme-webroot`, `/var/www/acme`) are therefore not
  load-bearing for renewal.

## 7. Logs

| what | where |
|------|-------|
| kalki containers (api, worker, caddy, mariadb, redis) | `docker logs <name>`; json-file driver capped 10 MB x 3 |
| Caddy access/error (stderr) | `docker logs kalki-caddy` |
| named tunnel cloudflared | `journalctl -u kalki-gateway-tunnel` |
| host nginx | `/var/log/nginx/access.log`, `/var/log/nginx/error.log` |
| KALKI health supervisor | `/var/log/kalki-health.log` |
| R2 offsite backup | `/var/log/kalki-r2-backup.log` (after first cron run) + syslog tag `kalki-r2-backup` |
| AstraDesk backup | `/opt/astradesk/backups/backup.log` |
| AstraDesk watchdog | `/opt/astradesk/watchdog/astradesk-watch.audit.log` |
| AstraDesk quick tunnel | `/opt/astradesk/watchdog/tunnel.log`, `tunnel-heal.log` |

## 8. Day-2 quick reference

```bash
# API health, local and through the public tunnel
curl -s http://127.0.0.1:8000/api/v1/ops/health
curl -s https://gateway.kalki-intelligence.in/api/v1/ops/health

# Caddy through the internal SNI path
curl -sk --resolve api.kalki-intelligence.in:8444:127.0.0.1 \
  https://api.kalki-intelligence.in:8444/api/v1/ops/health

# stack status
cd /opt/kalki/compose && docker compose ps

# tunnel status
systemctl status kalki-gateway-tunnel --no-pager

# certificate expiry
openssl x509 -in /opt/kalki/compose/certs/fullchain.pem -noout -dates

# health supervisor history
tail -n 50 /var/log/kalki-health.log
```

## 9. Known drift and open items (2026-12-23)

1. AstraDesk 03:30 backup has failed on 2026-12-22 and 2026-12-23 (`astradesk-pg` missing
   at run time); the R2 job archives the last good AstraDesk backup until this is fixed.
2. Public `:80` is answered before reaching the box, although config comments assume it
   reaches the box. Public `:443` is intercepted.
3. `CONTRACT.md` references `scripts/deploy.sh`; it does not exist.
4. The Caddyfile comments describe HTTP-01; acme.sh renews via DNS-01.
5. A legacy quick-tunnel container `kalki-tunnel` still runs outside compose.
6. The root `README.md` was deleted in commit `061ed28`; a minimal one was re-added with a
   Production pointer.
7. `kalki-worker` was restarted by the health supervisor at 18:00 UTC after a stale tick;
   it is healthy again, but the tick staleness is worth watching.

