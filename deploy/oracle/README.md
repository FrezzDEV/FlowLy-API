# Oracle Cloud Always Free deployment

This deploys the existing FlowLy FastAPI application without changing its routes or business logic:

- Ubuntu ARM64 VM (OCI Ampere A1, within Always Free limits)
- Docker Compose
- Existing FastAPI Dockerfile
- PostgreSQL 17 with a persistent Docker volume
- Caddy for automatic HTTPS
- DuckDNS for a free hostname (no purchased domain required)

The API is only exposed on the private Compose network. PostgreSQL is not published to the Internet.

## 1. Create the Oracle VM

In Oracle Cloud, create an Ubuntu ARM64 VM in your tenancy's home region. Keep the total A1 allocation within the Always Free allowance: at most 2 OCPUs and 12 GB RAM. Select an Always Free eligible image/shape and assign a public IPv4 address.

Create ingress rules in the VM's subnet security list or network security group:

| Protocol | Port | Source | Purpose |
|---|---:|---|---|
| TCP | 22 | Your IP only | SSH administration |
| TCP | 80 | 0.0.0.0/0 | Let's Encrypt HTTP validation and redirect |
| TCP | 443 | 0.0.0.0/0 | HTTPS API |
| UDP | 443 | 0.0.0.0/0 | HTTP/3 (optional) |

Do not open PostgreSQL port 5432 or API port 8000 publicly. Also check Ubuntu's host firewall if UFW is enabled.

## 2. Create a free stable hostname

A purchased domain is not required for this setup. Create a free subdomain at https://www.duckdns.org/ and note its subdomain name and token.

The DuckDNS container in Compose keeps the hostname pointed at the VM's current public IPv4 address. Caddy obtains and renews the HTTPS certificate automatically. The hostname must resolve to the VM and ports 80/443 must be reachable for certificate issuance.

## 3. Install Docker and clone the repository

Connect over SSH, then run:

```bash
sudo apt-get update
sudo apt-get install -y ca-certificates curl git
curl -fsSL https://get.docker.com | sudo sh
sudo usermod -aG docker "$USER"
```

Log out and back in so the Docker group membership applies. Then:

```bash
git clone https://github.com/FrezzDEV/FlowLy-API.git
cd FlowLy-API
cp deploy/oracle/.env.example deploy/oracle/.env
nano deploy/oracle/.env
```

Fill in the DuckDNS values, a strong random JWT secret, a strong PostgreSQL password, and the existing Last.fm key if one is configured in Render. Keep this file private; it is ignored by Git.

Generate secrets on the VM:

```bash
openssl rand -hex 32
openssl rand -hex 24
```

Use the first value for JWT_SECRET and the second for POSTGRES_PASSWORD. Hex values avoid URL-encoding problems in the PostgreSQL connection URL.

Set FLOWLY_DOMAIN to the full DuckDNS hostname (for example, `flowly-api.duckdns.org`) and DUCKDNS_SUBDOMAIN to only its left-hand label (for example, `flowly-api`).

## 4. Start the stack

From the repository root:

```bash
docker compose --env-file deploy/oracle/.env -f compose.oracle.yml config
docker compose --env-file deploy/oracle/.env -f compose.oracle.yml up -d --build
docker compose --env-file deploy/oracle/.env -f compose.oracle.yml ps
docker compose --env-file deploy/oracle/.env -f compose.oracle.yml logs -f api caddy duckdns
```

Wait for the API health check to become healthy and for Caddy to issue the certificate. Verify:

```bash
curl -fsS https://YOUR-SUBDOMAIN.duckdns.org/health
```

Expected response includes `"status":"ok"` and `"database":"ok"`.

## 5. Preserve existing production data

Do not point the new deployment at an empty database and assume user profiles will appear. Before cutover, identify the actual production database used by Render and take a PostgreSQL dump. Do not paste database URLs, passwords, or tokens into chat or commit them.

On a machine with PostgreSQL client tools, use the Render External Database URL privately:

```bash
pg_dump --format=custom --no-owner --no-acl --file=flowly-prod.dump "$RENDER_DATABASE_URL"
```

Copy the dump securely to the Oracle VM. Start only the database service first:

```bash
docker compose --env-file deploy/oracle/.env -f compose.oracle.yml up -d db
```

Restore into the new database (the password is read from the private env file; do not put it in shell history):

```bash
set -a
. deploy/oracle/.env
set +a
docker compose --env-file deploy/oracle/.env -f compose.oracle.yml exec -T db sh -c 'PGPASSWORD="$POSTGRES_PASSWORD" pg_restore --clean --if-exists --no-owner --no-acl -U flowly -d flowly' < flowly-prod.dump
unset POSTGRES_PASSWORD JWT_SECRET DUCKDNS_TOKEN
```

If the Render database is not PostgreSQL, stop and plan a format-specific export/import instead; do not run pg_dump against SQLite.

The application currently runs SQLAlchemy metadata initialization and an idempotent catalog column upgrade at startup. Still, test the restored database before switching the mobile client.

## 6. Cut over the Android client

The current app may have the Render URL configured in its API base URL. Search the FlowLy-v2 repository for `flowly-api-ibmc.onrender.com` and replace only that base URL with:

```
https://YOUR-SUBDOMAIN.duckdns.org
```

Build a test APK and verify health, search, artist radio, lyrics, authentication/anonymous profile, favorites, history, and playback metadata. The API does not proxy audio; NewPipe resolution remains on the Android client.

Keep Render running until the new endpoint and restored user data have been verified on a real device. Only then disable the Render service. Do not delete the old database or its backups until the rollback window has passed.

## 7. Operations

```bash
# Status
docker compose --env-file deploy/oracle/.env -f compose.oracle.yml ps

# API logs
docker compose --env-file deploy/oracle/.env -f compose.oracle.yml logs --tail=200 api

# Restart API
docker compose --env-file deploy/oracle/.env -f compose.oracle.yml restart api

# Update to a newer main commit
git pull --ff-only
docker compose --env-file deploy/oracle/.env -f compose.oracle.yml up -d --build

# Backup database
set -a && . deploy/oracle/.env && set +a
docker compose --env-file deploy/oracle/.env -f compose.oracle.yml exec -T db sh -c 'PGPASSWORD="$POSTGRES_PASSWORD" pg_dump -Fc -U flowly flowly' > "flowly-$(date +%F).dump"
unset POSTGRES_PASSWORD JWT_SECRET DUCKDNS_TOKEN
```

Store database backups off the VM as well. A Docker volume protects against container recreation, not VM loss.

## Important Always Free caveats

OCI documents Always Free resources as available for the life of the account, but capacity for A1 instances can be unavailable in some regions. OCI also reserves the right to reclaim compute instances it determines are idle under its published seven-day utilization criteria. Therefore Always Free is a zero-cost option, not a contractual 24/7 uptime guarantee. Keep off-VM database backups and retain Render during the migration/rollback period.

References:
- https://www.oracle.com/cloud/free/
- https://docs.oracle.com/en-us/iaas/Content/FreeTier/freetier_topic-Always_Free_Resources.htm
- https://www.duckdns.org/
- https://caddyserver.com/docs/automatic-https
