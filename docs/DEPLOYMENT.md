# Deploying Custom MCP

This is the operator walkthrough for running the single-instance gateway with
Docker. Read [`docs/SECURITY.md`](SECURITY.md) first.

## What you are deploying

- One `app` container built from the repository `Dockerfile`, running as the
  non-root user `app` (uid 10001), one uvicorn worker, with 512 MB RAM and 0.2
  vCPU limits in the shipped `docker-compose.yml`.
- One persistent 6 GB block volume mounted at `/data` (`DATA_DIR`). All
  persistent state lives there: `state.db` (SQLite WAL, `synchronous=FULL`),
  plugin ZIPs (`packages/`), extracted code (`plugins/`) and scratch (`tmp/`).
- No Redis service, no second replica. An exclusive lock file
  `DATA_DIR/instance.lock` makes a second process fail at startup.

> **Read the warnings at the bottom of this page before going to production.**

## Prerequisites

- Docker Engine with the Compose v2 plugin.
- A persistent block disk/volume mounted at `/data` (6 GB recommended).
- A public HTTPS origin with a TLS-terminating reverse proxy.
- An MCP secret (`MCP_SECRET`), a dashboard password (`DASHBOARD_PASS`) and a
  separate credential master key (`CREDENTIALS_MASTER_KEY`).

## Required environment

| Variable | Required | Notes |
|----------|----------|-------|
| `MCP_SECRET` | **Yes** | Bearer secret for API/MCP auth. Not accepted for dashboard login. No length/complexity restrictions; a strong value is recommended (`python -c "import secrets; print(secrets.token_urlsafe(48))"`). |
| `DASHBOARD_PASS` | **Yes** | Password for dashboard login (`/login`). Not accepted as an MCP bearer token. No length/complexity restrictions. |
| `CREDENTIALS_MASTER_KEY` | **Yes** | 32-byte AES-256-GCM key encoded as URL-safe base64 or 64 hex chars. Generate with `python -c "import base64,secrets; print(base64.urlsafe_b64encode(secrets.token_bytes(32)).decode())"`. Set it in the hosting platform's secret settings and keep an offline copy. There is no default or auto-generated key. Startup fails if it is missing or cannot decrypt existing credentials. Read once at startup and removed from `os.environ`. |
| `BASE_URL` | **Yes** | Public bare `http(s)` origin, no path/trailing slash/query. `https://` enables Secure session cookies. |

Optional defaults (see `.env.example`): `DATA_DIR=/data`, `HOST=0.0.0.0`,
`PORT=8000`, `COOKIE_SECURE` (derived from `BASE_URL`), `SESSION_TTL_HOURS=168`,
`LOG_LEVEL=INFO`, `PLUGIN_IDLE_SECONDS=300`, `MAX_TOOL_CALLS=2`,
`TOOL_QUEUE_MAX=8`, `TOOL_QUEUE_WAIT_SECONDS=10`, `MEMORY_SOFT_LIMIT_MB`
(80% of the cgroup limit or 400 if unknown), `PING_INTERVAL_SECONDS=900`,
`PING_TIMEOUT_SECONDS=10`, `PING_FAIL_THRESHOLD=3`, `SCRIPT_TIMEOUT_SECONDS=60`,
`SCRIPT_CPU_SECONDS=5`, `SCRIPT_MEMORY_MB=32`, `SCRIPT_MAX_CALLS=100`,
`SCRIPT_MAX_CONCURRENT=1`, `RESULT_TTL_SECONDS=3600`, `RESULT_MAX_KB=1024`,
`RESULT_TOTAL_MAX_MB=500`.

The app fails at startup if `DATA_DIR` is not writable, if the master key is
missing/malformed or cannot decrypt stored credentials, if more than one
uvicorn worker is configured, or if another process holds the instance lock.

## Build and run

```bash
docker build -t custom-mcp .
cp .env.example .env
# edit .env: set MCP_SECRET, DASHBOARD_PASS, BASE_URL and CREDENTIALS_MASTER_KEY
docker compose up -d --build
docker compose ps
curl -fsS http://127.0.0.1:8000/healthz
# {"status":"ok"}
```

`GET /healthz` returns `200 {"status":"ok"}` when the SQLite state database is
reachable and `503` when it is not. The image `HEALTHCHECK` probes the same
endpoint. Stop with `docker compose down` (keeps the `data` volume);
`docker compose down -v` deletes it.

Open the dashboard at `/`; unauthenticated browsers are redirected to `/login`
and sign in with `DASHBOARD_PASS`.

## HTTPS reverse proxy (nginx)

Terminate TLS at the proxy and forward to port 8000. MCP streamable HTTP must not
be buffered and needs long read timeouts:

```nginx
server {
    listen 443 ssl;
    server_name mcp.example.com;
    ssl_certificate     /etc/letsencrypt/live/mcp.example.com/fullchain.pem;
    ssl_certificate_key /etc/letsencrypt/live/mcp.example.com/privkey.pem;

    location / {
        proxy_pass http://127.0.0.1:8000;
        proxy_http_version 1.1;
        proxy_set_header Connection "";
        proxy_set_header Upgrade $http_upgrade;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_buffering off;
        proxy_request_buffering off;
        proxy_read_timeout 3600s;
        proxy_send_timeout 3600s;
    }
}
```

Set `BASE_URL=https://mcp.example.com` to match. Login rate limiting keys on the
transport peer IP and deliberately ignores `X-Forwarded-For`; behind a proxy all
logins share the proxy bucket. The application does not terminate TLS.

## Volumes, state and backups

- `data` mounted at `/data`: `state.db` (plus WAL/SHM files), `packages/*.zip`,
  `plugins/*`, `tmp/*`, `instance.lock`. Losing this volume loses installed
  plugins and all dashboard/plugin state. Credentials inside `state.db` are
  AES-GCM encrypted; the master key is **not** stored there.
- Application backup: Settings -> **Download backup** streams a ZIP from
  `/api/backup`. Format v2 includes account metadata (id, label, note, auth mode,
  status), plaintext plugin data, and **encrypted** credential ciphertexts.
  `backup.json` carries `encrypted: true` and an encrypted `check_value`.
  Restore (`POST /api/restore`, `mode=skip|replace`, optional `slugs=a,b`)
  decrypts the check value and every secret before changing anything; a wrong
  master key fails with 422 and modifies nothing. Restore also accepts legacy v1
  plaintext backups, placing their credentials into the `default` account.

Back up the master key separately and offline. **Losing the master key loses
every credential**; restoring a new-format backup requires the same key.

## Upgrading from the Redis version

There is no automatic Redis-to-SQLite migration tool. To preserve existing
plugins and credentials:

1. Before upgrading, use the **old version's** Settings -> **Download backup**
   to export a portable backup ZIP (legacy v1 format) and store it safely.
2. Stop the old stack. Upgrade the code and start the new version with
   `CREDENTIALS_MASTER_KEY` set. `REDIS_URL` is ignored; if it is present while
   the new database is empty, startup logs a clear warning pointing back to
   these steps.
3. Open the dashboard and restore that backup via Settings -> **Restore** (or
   `POST /api/restore`). Legacy credentials are put into each plugin's `default`
   account and reconnected using their stored auth mode.
4. Add additional accounts in each plugin dialog (label, note, auth mode) as
   needed; configure their credentials via account Connect.

On subsequent upgrades, new-format backups already include encrypted secrets.
Restore them with the same `CREDENTIALS_MASTER_KEY`.

## Logs and health

- Service logs are structured JSON on stdout: `docker compose logs -f app`.
- Per-plugin logs are redacted, capped at 200 entries, stored in SQLite and
  shown in the dashboard (default last 50).
- `GET /healthz` is public, `Cache-Control: no-store`, and checks SQLite.

## Required warnings

1. **Losing `CREDENTIALS_MASTER_KEY` loses every credential.** Keep it in the
   platform secret store and an offline copy outside `/data`; never commit it.
   Startup fails rather than starting with undecryptable credentials.
2. **Trusted plugin code can read the remaining environment.** Plugins are
   trusted in-process Python. The master key is removed from `os.environ` at
   startup, but a plugin can still read `MCP_SECRET`, `DASHBOARD_PASS`, `DATA_DIR` and other
   variables, access the network/filesystem as the runtime user, and inspect
   in-process state. There is no sandbox. Only install plugins you trust.
3. **Backups are sensitive.** New backups keep secrets encrypted, but contain
   account metadata and plaintext plugin data, and old v1 archives are
   plaintext. Treat every backup like a password; store it encrypted.
4. **Single instance only.** Do not run multiple replicas or workers against one
   data directory. The instance lock rejects a second process; more than one
   uvicorn worker fails at startup. One worker only is the supported deployment.
5. **HTTPS is required outside local use.** `MCP_SECRET`, bearer tokens and
   dashboard sessions cross the wire on API/MCP calls. Terminate TLS at a reverse
   proxy and set `BASE_URL` to the `https://` origin.

## Local (non-Docker) quick start

```bash
uv sync
export MCP_SECRET="a-strong-secret-value"
export DASHBOARD_PASS="a-dashboard-password"
export CREDENTIALS_MASTER_KEY="$(python -c 'import base64,secrets; print(base64.urlsafe_b64encode(secrets.token_bytes(32)).decode())')"
export BASE_URL="http://127.0.0.1:8000"
export DATA_DIR="./data"
uv run custom-mcp
```

The dashboard is at `http://127.0.0.1:8000/` and health at `/healthz`.
