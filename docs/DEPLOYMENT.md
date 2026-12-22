# Valhalla Tutor &mdash; Production Deployment Guide (Ubuntu)

This guide provides end-to-end instructions for deploying, updating, and maintaining Valhalla Tutor on an Ubuntu 22.04 / 24.04 LTS server.

---

## 1. System Architecture & Overview

* **Host-level Nginx**: Terminates TLS/HTTPS, enforces rate limiting on login routes, manages SSL via Certbot, and proxies requests to the active Blue/Green upstream (`127.0.0.1:8001` or `127.0.0.1:8002`) via `/etc/nginx/snippets/valhalla-upstream.conf`.
* **valhalla_web_blue / valhalla_web_green**: FastAPI + Uvicorn slots with one worker each, non-root execution (`appuser:10001`), persistent `/app/data` and `/app/uploads` volumes, `AUTO_MIGRATE=false` in production, startup schema-compatibility enforcement (`python -m app.cli check-schema`), and `/health/ready` verification before Nginx traffic cutover. Route traffic to one active slot so chat push and presence share the same process. Clients reconnect following cutover and chat polling continues to read persisted messages.
* **valhalla_db**: PostgreSQL 16 on private Docker network `valhalla_network` (never exposed to host or internet), persistent data in `postgres_data`, host backup mounting to `./backups`.

Set `PUBLIC_BASE_URL` to the canonical HTTPS URL when using a reverse proxy. Chat accepts browser WebSockets from that origin. With the setting unset, it checks the host and scheme resolved by Uvicorn.

---

## 2. Server Prerequisites (Fresh Ubuntu Installation)

```bash
# 1. Update OS packages
sudo apt update && sudo apt upgrade -y

# 2. Install Docker & Docker Compose plugin
sudo apt install -y ca-certificates curl gnupg lsb-release
sudo mkdir -p /etc/apt/keyrings
curl -fsSL https://download.docker.com/linux/ubuntu/gpg | sudo gpg --dearmor -o /etc/apt/keyrings/docker.gpg
echo "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/docker.gpg] https://download.docker.com/linux/ubuntu $(lsb_release -cs) stable" | sudo tee /etc/apt/sources.list.d/docker.list > /dev/null
sudo apt update
sudo apt install -y docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin

# 3. Add current user to docker group
sudo usermod -aG docker $USER
newgrp docker

# 4. Install host Nginx and Certbot
sudo apt install -y nginx certbot python3-certbot-nginx
```

---

## 3. Initial Project Setup

```bash
# 1. Clone repository to deployment location
cd /var/www  # or your preferred deployment directory
git clone <repository_url> valhalla-tutor
cd valhalla-tutor

# First installation only. Keep an existing .env in place.
test -f .env || (umask 077 && cp .env.example .env)
nano .env
mkdir -p backups
bash scripts/setup.sh
```

Set `PUBLIC_BASE_URL` to the public HTTPS origin and `BACKUP_AGE_RECIPIENT` to the public age recipient for Telegram backups. Keep the private recovery identity offline. Leave the database and secret placeholders in place to use the setup prompts. Setup generates secrets for a new installation and prompts for the tutor account. Store a protected copy of the resulting configuration off the VPS.

Setup requires running host Nginx and access to sudo or root. It initializes an empty database, starts blue, checks readiness, writes the upstream snippet and records the active slot. A repeat run preserves the configured database and secrets. It keeps an already running slot, including green. Use `bash scripts/manage.sh update` for existing schema upgrades, legacy transitions and application changes.

## 4. Host Nginx and TLS

Point DNS at this server. Obtain a certificate before enabling the TLS site. On a new host with a working default HTTP site, run the following commands after replacing `your-domain.com`.

```bash
sudo certbot certonly --nginx -d your-domain.com
sudo cp nginx/valhalla.conf /etc/nginx/sites-available/valhalla.conf
# Replace your-domain.com throughout, including certificate paths.
sudo nano /etc/nginx/sites-available/valhalla.conf
sudo ln -s /etc/nginx/sites-available/valhalla.conf /etc/nginx/sites-enabled/
sudo nginx -t
sudo systemctl reload nginx
curl -f https://your-domain.com/health/ready
```

Keep the upstream include in the site configuration. Setup and deployment manage `/etc/nginx/snippets/valhalla-upstream.conf` using the active slot's loopback port.

## 5. Operations and Maintenance Runbook

```bash
bash scripts/manage.sh status
bash scripts/manage.sh logs
```

### Safe Blue/Green Management (`scripts/manage.sh`)

For production VPS updates and operations, use `scripts/manage.sh`:

```bash
# Inspect active Blue/Green slot, Nginx upstream target, DB/Alembic revision, and /health/ready
bash scripts/manage.sh status

# Locked Blue/Green update:
# 1. Acquires .deploy.lock (prevents concurrent deployments/restores)
# 2. Pulls code (unless --no-pull) and builds new web image while the active slot serves traffic
# 3. Inspects pending migrations (`python -m app.cli migration-plan`)
# 4. If migrations are pending (short maintenance window):
#    - Refuses --skip-backup (a verified pre-migration backup is mandatory)
#    - Stops all running web slots before backup and migration so old code never reads migrated schema
#    - Runs `scripts/backup.sh --no-telegram` and verifies a non-empty archive was produced
#    - Sets `.deploy-migration-in-progress`, executes `alembic upgrade head` ONCE, clears marker
#    - Starts target slot and requires consecutive HTTP 200 checks on /health/ready
# 5. If 0 migrations are pending (code-only update):
#    - Runs optional backup, starts standby slot, verifies /health/ready, switches Nginx, stops old slot
bash scripts/manage.sh update
bash scripts/manage.sh update --skip-backup   # allowed ONLY when 0 migrations are pending
bash scripts/manage.sh update --no-pull       # deploy already-checked-out commit

# Guarded rollback to previous compatible image/slot (never downgrades DB automatically)
bash scripts/manage.sh rollback

# Stack lifecycle & logs
bash scripts/manage.sh start
bash scripts/manage.sh stop
bash scripts/manage.sh restart
bash scripts/manage.sh logs
```

#### Failure Handling & Rollback Across Schema Migrations

* **Migration failure with unchanged DB**: If `alembic upgrade head` fails cleanly and the Alembic revision in `alembic_version` did not change, `manage.sh update` clears `.deploy-migration-in-progress` and restarts the previous slot automatically.
* **Partial/dirty migration failure**: If `alembic_version` changed or is unreadable after a migration error, `.deploy-migration-in-progress` stays on `/app/data` and all web containers remain stopped (`entrypoint.sh` refuses startup). Inspect the DB, restore from the pre-migration backup printed by `manage.sh` via `./scripts/restore.sh`, or fix the migration before starting `web`.
* **Post-migration startup/readiness failure**: If the new slot fails `/health/ready` after migrations succeeded, `manage.sh update` stops the unhealthy container, keeps Nginx untouched, and **never** restarts the old slot or runs `alembic downgrade`. Fix and re-deploy, or explicitly restore the pre-migration backup with `./scripts/restore.sh` before rolling back.
* **Rollback across incompatible schema**: `./scripts/manage.sh rollback` verifies that the target rollback image's Alembic head matches the live database before starting or routing traffic to it. If incompatible, rollback aborts without modifying the DB or stopping the active slot. To revert across a schema change, first restore the pre-migration backup (`./scripts/restore.sh <backup_archive>`), then run `./scripts/manage.sh rollback`.

### Manual Application Update Workflow
```bash
# 1. Create a verified backup BEFORE updating
./scripts/backup.sh --no-telegram

# 2. Pull latest code and rebuild image
git pull origin main
docker compose --profile blue build web_blue

# 3. Stop running web slots, run migrations once, verify schema, then start slot
docker compose --profile blue run --rm --no-deps --entrypoint "" -e AUTO_MIGRATE=false web_blue alembic upgrade head
docker compose --profile blue up -d --no-deps web_blue

# 4. Verify deployment readiness
docker compose --profile blue ps
curl -f http://127.0.0.1:8001/health/ready
```

### Database Backup & Restore

```bash
# Backup database (Compressed custom format)
docker compose exec -T db pg_dump -U postgres -d valhalla_db -F c -b -v -f /var/lib/postgresql/backups/valhalla_$(date +%Y%m%d_%H%M%S).dump

# Restore database from a backup file
# WARNING: This overwrites target database data!
docker compose exec -T db pg_restore -U postgres -d valhalla_db -c -v /var/lib/postgresql/backups/<backup_filename>.dump
```

### Uploaded Files (Booklets & Report Cards) Backup & Restore

```bash
# Backup uploads volume to a compressed archive
docker compose exec -T web tar -czf - -C /app uploads > backups/uploads_$(date +%Y%m%d_%H%M%S).tar.gz

# Restore uploads archive into volume
docker compose exec -i web tar -xzf - -C /app < backups/<uploads_filename>.tar.gz
```

### Manual Database Migrations (When AUTO_MIGRATE=false)
```bash
# Run pending migrations
docker compose exec web alembic upgrade head

# Inspect current database revision
docker compose exec web alembic current

# View migration history
docker compose exec web alembic history
```

---

## 6. AI Support Privacy & Reliability

* **Data Minimization & Redaction**: When enabled in **Tutor → Settings → AI Support**, `/api/support-chat` transmits only the user's current support message (capped at 1,000 chars), up to 6 recent support-widget turns (500 chars/turn, 2,400 chars total), and role-scoped platform instructions. Common credentials, tokens, DB URLs, emails, Iranian phone numbers, IBANs, and card numbers are redacted before transmission. Student grades, private chat history, and internal DB records are never sent.
* **Server-Side Secrets & Transport**: Gemini/Groq API keys are encrypted at rest with `SECRET_KEY`, never returned to browsers or logs, and sent over outbound `httpx` clients configured with `follow_redirects=False` and bounded timeouts (4s connect, 10s read).
* **User Disclosure**: Both the floating support widget (`#vt-ai-support-disclosure`) and the tutor settings page display clear notices that messages are processed by an external AI provider.
* **Quotas, Concurrency & Circuit Breaking**: Requests require an authenticated student/tutor session + CSRF token and are bounded by per-user/IP limits (5/min, 25/day), a global daily cap (500/day), 4 concurrent in-flight AI slots (HTTP 503 when saturated), and a per-provider circuit breaker (3 retryable failures -> 60s cooldown) so AI outages never disrupt core endpoints.

---

## 7. Pre-Launch Full Test Verification (Docker + PostgreSQL 16)

Before going live on the Linux VPS, run the entire pytest suite (including all `TestClient` route tests and `test_postgres_integration.py` against real PostgreSQL 16):

```bash
chmod +x scripts/run_docker_tests.sh
./scripts/run_docker_tests.sh
```

This starts `db`, waits for PostgreSQL readiness, builds `web`, mounts `./tests` read-only into a disposable container, and runs `pytest -q` against `postgres:16-alpine`.
