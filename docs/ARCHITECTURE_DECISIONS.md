# Architecture decisions

Short ADR-style records for infrastructure choices on the KALKI production box.
Format: status, context, decision, evidence, consequences. Dates are when a decision
was recorded or re-verified; where a date is not provable from the box it says so.

## ADR-001: Cloudflare is the DNS authority

- Status: accepted (re-verified 2026-12-23)
- Context: the console was served from Vercel, whose DNS is the default place to put
  the zone. The console, gateway and edge all need Cloudflare-managed records (proxied
  hostnames, named tunnels, the R2 bucket, Workers/D1 for the edge). One authoritative
  zone avoids split-horizon records between two providers.
- Decision: Cloudflare hosts the zone. Proxied (orange-cloud) records for the console
  and gateway; `api.kalki-intelligence.in` stays DNS-only.
- Evidence:
  `dig +short NS kalki-intelligence.in` -> `arushi.ns.cloudflare.com`,
  `tanner.ns.cloudflare.com`; `dig +short SOA kalki-intelligence.in` ->
  `arushi.ns.cloudflare.com. dns.cloudflare.com. ...`. No Vercel nameservers
  (`ns1/ns2.vercel-dns.com`) remain authoritative.
- Consequences: Cloudflare is a hard dependency for the gateway and console
  hostnames; the edge worker (Workers, D1, KV, R2) lives in the same account.
  The exact migration date is not verifiable from this box.

## ADR-002: Named Cloudflare tunnel for the gateway, not a quick tunnel

- Status: accepted (2026-12-23)
- Context: a `trycloudflare.com` quick tunnel gets a random hostname, and every
  restart hands out a new one. The console proxy then points at a dead or
  stranger-owned name. AstraDesk still runs a quick tunnel and its heal log shows the
  churn: `stale https://... -> restarted -> https://...` every few minutes.
- Decision: the KALKI gateway is exposed by a named tunnel `kalki-gateway`, run as
  `kalki-gateway-tunnel.service`, with origin `http://127.0.0.1:8000` and the stable
  hostname `gateway.kalki-intelligence.in`.
- Evidence: `/etc/systemd/system/kalki-gateway-tunnel.service`
  (`ExecStart=/usr/local/bin/cloudflared tunnel --no-autoupdate run`,
  `EnvironmentFile=/etc/kalki/gateway-tunnel.env`, `Restart=always`);
  `TUNNEL_ID=06c3dccc-0077-43a5-bff4-728273819f85`;
  `journalctl -u kalki-gateway-tunnel` shows `originService=http://127.0.0.1:8000`;
  `curl https://gateway.kalki-intelligence.in/api/v1/ops/health` -> 200.
- Consequences: inbound web ports are not needed for the gateway (outbound-only).
  The tunnel token is a credential: `/etc/kalki/gateway-tunnel.env` is 0600. Quick
  tunnels still exist elsewhere (AstraDesk `astradesk-tunnel.service`, and the legacy
  `kalki-tunnel` container) and are not part of this decision.

## ADR-003: Refuse ephemeral trycloudflare origins in code

- Status: accepted (2026-12-23, commit `1443e84`)
- Context: a quick-tunnel URL left in configuration looks valid but dies on the next
  reboot, and the hostname can be re-registered by anyone. A stale value broke sign-in.
- Decision: the console proxy ignores any `KALKI_API_PROXY_ORIGIN` ending in
  `.trycloudflare.com` and falls back to `https://gateway.kalki-intelligence.in`.
- Evidence: `web/lib/gateway-proxy.ts` (`CONFIGURED_ORIGIN && !/\.trycloudflare\.com$/i.test(...) ? ... : 'https://gateway.kalki-intelligence.in'`).
  Commit message: "fix(web): never trust an ephemeral trycloudflare origin for the gateway proxy".
- Consequences: production cannot be pointed at a quick tunnel by environment alone.
  Residual: `web/next.config.ts` still defaults an image `remotePatterns` hostname to a
  trycloudflare URL; that value is only used for image allow-listing, not for the proxy.

## ADR-004: SNI multiplexing on the one forwarded web port instead of relying on direct 443

- Status: accepted (2026-12-23)
- Context: the box needs to serve both TLS (Caddy, API origin) and plain HTTP vhosts
  (kalki-api ACME webroot, n8n, setu, siddhi) on the provider's web port, while public
  443 is intercepted upstream. Caddy cannot share a port with nginx.
- Decision: host nginx owns port 80 and runs `ssl_preread`; TLS ClientHello with SNI
  `api.kalki-intelligence.in` is passed untouched to Caddy on `127.0.0.1:8444`,
  everything else goes to nginx HTTP on `127.0.0.1:8081`. Caddy keeps a public `:443`
  listener as well, but it is not the path the mux uses.
- Evidence: `/etc/nginx/stream.conf` and `nginx -T` (stream block with
  `ssl_preread on; proxy_pass $kalki_stream_upstream;`), Caddy published as
  `127.0.0.1:8444:8444` plus `443:443` (`docker compose ps`), site key
  `{$KALKI_API_HOST}:443, {$KALKI_API_HOST}:8444` in `compose/Caddyfile`.
  Internal test: `curl -sk --resolve api.kalki-intelligence.in:8444:127.0.0.1 https://api.kalki-intelligence.in:8444/api/v1/ops/health` -> 200.
- Consequences: no TLS termination in nginx; Caddy sees the real TLS connection.
  Caveat measured 2026-12-23: public `:80` is answered upstream (generic Caddy 308) and
  does not reach this mux, so the mux currently only serves traffic that reaches the box
  by other means. Re-check before assuming :80 is forwarded.

## ADR-005: No SSE or WebSocket in Durable Objects

- Status: accepted
- Context: the console needs live streams (`/api/v1/stream`, `/api/v1/stream/map`).
  Durable Objects would add per-connection state and spend at the Cloudflare edge, and
  the origin already has Redis pub/sub.
- Decision: SSE is served by FastAPI + Redis pub/sub at the origin; the edge worker uses
  static assets, KV, D1, R2 and Queues only - no Durable Objects, no SSE/WebSocket.
- Evidence: `edge/README.md` checklist "No Durable Objects, no SSE/WebSocket anywhere";
  `edge/wrangler.jsonc` has no `durable_objects` binding;
  `web/CLOUDFLARE_GUARDRAILS.md` section 2 "Do NOT deploy Cloudflare Durable Objects for
  WebSockets or SSE fanout"; SSE routes in `web/app/api/v1/stream/**` are Edge runtime
  pass-throughs to the gateway, not edge state.
- Consequences: streams terminate at the VPS, so the tunnel and the API are on the
  critical path for live updates. The guardrails doc's description of the stream path
  (Caddy -> API via `kalki-tunnel`) predates the named tunnel that now goes straight to
  `127.0.0.1:8000`.

## ADR-006: R2 offsite backups

- Status: accepted (2026-12-23)
- Context: local backups on the same disk do not survive disk loss, ransomware or a
  mistaken `rm`. The Cloudflare account already has an R2 bucket used by the edge.
- Decision: nightly cron at 04:15 dumps all MariaDB databases plus the latest AstraDesk
  backup, uploads them to `kalki-r2-vault` via rclone, verifies with `rclone check`, and
  prunes objects older than 30 days.
- Evidence: crontab `15 4 * * * /opt/kalki/scripts/r2-offsite-backup.sh ...`;
  the script (bucket `kalki-r2-vault`, remote `kalki-r2` from `/etc/kalki/rclone.conf`,
  0600); `rclone lsf kalki-r2:kalki-r2-vault --max-depth 1` -> `backups/`;
  `edge/wrangler.jsonc` binds `ARCHIVE` to the same bucket.
- Consequences: backup credentials live on the host in `rclone.conf`; the AstraDesk
  backup it archives is currently failing at 03:30, so until that is fixed the offsite
  copy contains the last good AstraDesk snapshot. The worker's separate R2 archive lane
  is disabled (`KALKI_R2_BUCKET`/`KALKI_R2_ENDPOINT` empty).

## ADR-007: Health supervisor with capped restarts

- Status: accepted (2026-12-23)
- Context: an unsupervised restart loop can mask a broken deploy and thrash the box;
  doing nothing leaves a wedged worker until someone notices. The worker's ARQ loop can
  stop ticking while redis and the control schema still look fine.
- Decision: `kalki-health.timer` runs every 5 minutes. It probes the API, the AstraDesk
  gateway and the worker loop beat. It restarts only `kalki-worker`, only after 3
  consecutive worker failures, and at most once per 30 minutes. AstraDesk has its own
  watchdog with 300 s cooldown and max 3 restarts per hour.
- Evidence: `/usr/local/bin/kalki-health.sh`,
  `/etc/systemd/system/kalki-health.{service,timer}`, `/var/log/kalki-health.log`
  (17:55 streak=2, 18:00 streak=3 then "restarting kalki-worker after 3 failures");
  `/opt/astradesk/watchdog/astradesk-watch.sh`
  (`FAILURE_THRESHOLD=3`, `COOLDOWN_SECONDS=300`, `MAX_RESTARTS_PER_WINDOW=3`).
- Consequences: a persistent fault is restarted slowly, not aggressively; the log and
  the streak files are the first place to look. The cap means a dead worker can stay
  dead up to 30 minutes per attempt.

## ADR-008: No ufw host firewall

- Status: accepted (state re-verified 2026-12-23)
- Context: Docker publishes container ports by inserting DNAT rules in the nat table
  and ACCEPT rules in its own DOCKER filter chain, which are evaluated before a
  conventional ufw INPUT policy. Enabling ufw gives the appearance of a firewall while
  published container ports stay reachable. On this box ufw is not even installed as a
  service: `which ufw` finds no binary, `systemctl is-enabled ufw` fails, only a
  leftover `/etc/ufw` directory exists, and firewalld is inactive.
- Decision: do not rely on ufw. Exposure is controlled by publishing ports on
  `127.0.0.1` in compose (only Caddy's 443 is public) and by provider-level forwarding.
- Evidence: `iptables -S INPUT` -> `-P INPUT ACCEPT`; `iptables -t nat -S` shows Docker's
  `DOCKER` chain doing DNAT for published ports; `docker compose ps` shows
  `127.0.0.1:8000->8080/tcp` and `127.0.0.1:8444->8444/tcp`.
- Consequences: if host-level filtering is ever wanted it has to live in
  `DOCKER-USER`/iptables (or be done at the provider), not in a ufw rule set. The
  usual phrasing is "do not enable ufw because Docker bypasses it"; the measured
  state is stronger - ufw is absent, not merely disabled.

## ADR-009: Certificates via acme.sh DNS-01, Caddy serves static certs

- Status: accepted
- Context: Caddy's own ACME could not complete on this box, and the provider port mapping
  is unreliable (public :80 is not verified to reach the box). DNS-01 needs no inbound
  port and can be renewed from cron.
- Decision: acme.sh issues `api.kalki-intelligence.in` with DNS-01 using the Cloudflare
  API token, installs `fullchain.pem`/`privkey.pem` into `/opt/kalki/compose/certs`,
  and restarts Caddy after install. Caddy is configured with static `tls` files and never
  performs ACME itself.
- Evidence: `/root/.acme.sh/api.kalki-intelligence.in_ecc/...conf` (`Le_Webroot='dns'`,
  `Le_RealFullChainPath=/opt/kalki/compose/certs/fullchain.pem`, reload command decoding
  to `docker restart kalki-caddy`); acme.sh cron `28 2,8,14,20 * * *`; certificate
  notAfter 2027-03-23; `compose/Caddyfile` `tls /certs/fullchain.pem /certs/privkey.pem`.
- Consequences: the Cloudflare token in `compose/.env` is a credential that can edit the
  zone; certificate renewal is independent of inbound HTTP. Caddyfile comments still
  describe the older HTTP-01 webroot flow and should be read as history.

