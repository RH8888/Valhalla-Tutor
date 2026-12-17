# Valhalla Tutor &mdash; Production Deployment Guide (Ubuntu)

This guide provides end-to-end instructions for deploying, updating, and maintaining Valhalla Tutor on an Ubuntu 22.04 / 24.04 LTS server.

---

## 1. System Architecture & Overview

* **Host-level Nginx**: Terminates TLS/HTTPS, enforces rate limiting on login routes, manages SSL via Certbot, and proxies requests to the active Blue/Green upstream (`127.0.0.1:8001` or `127.0.0.1:8002`) via `/etc/nginx/snippets/valhalla-upstream.conf`.
* **valhalla_web_blue / valhalla_web_green**: FastAPI + Uvicorn slots with one worker each, non-root execution (`appuser:10001`), persistent `/app/data` and `/app/uploads` volumes, and `/health/db` verification before Nginx traffic cutover. Route traffic to one active slot so chat push and presence share the same process. Clients reconnect following cutover and chat polling continues to read persisted messages.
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

# 2. Prepare environment configuration
cp .env.example .env

# 3. Generate secure secrets
# Generate SECRET_KEY
openssl rand -hex 32
# Generate POSTGRES_PASSWORD
openssl rand -base64 24

# 4. Edit .env and configure real credentials
nano .env
# Set ENVIRONMENT=production
# Set DEBUG=False
# Set POSTGRES_PASSWORD=<generated_db_password>
# Set SECRET_KEY=<generated_secret_key>

# 5. Create backups directory on host
mkdir -p backups
```

---

## 4. Host Nginx & SSL Configuration (Blue/Green Upstream)

```bash
# 1. Create the initial Blue/Green upstream snippet on the host (one-time setup)
sudo mkdir -p /etc/nginx/snippets
sudo tee /etc/nginx/snippets/valhalla-upstream.conf >/dev/null <<'EOF'
upstream valhalla_backend {
    server 127.0.0.1:8001;
    keepalive 32;
}
EOF

# 2. Copy Nginx site template
sudo cp nginx/valhalla.conf /etc/nginx/sites-available/valhalla.conf

# 3. Edit domain name in configuration
sudo nano /etc/nginx/sites-available/valhalla.conf
# Replace 'your-domain.com' with your actual domain

# 4. Enable site configuration
sudo ln -s /etc/nginx/sites-available/valhalla.conf /etc/nginx/sites-enabled/
sudo rm -f /etc/nginx/sites-enabled/default

# 5. Obtain SSL certificate with Certbot
sudo certbot --nginx -d your-domain.com

# 6. Verify Nginx configuration and reload
sudo nginx -t
sudo systemctl reload nginx
```

---

## 5. Operations & Maintenance Runbook

### Deploy & Start Application
```bash
# Build image and start services in background
docker compose up -d --build

# Verify container statuses and healthchecks
docker compose ps
```

### Inspect Application Status & Health
```bash
# View live container logs
docker compose logs -f web

# Inspect database connectivity endpoint
curl -f http://127.0.0.1:8000/health/db

# View detailed healthcheck status
docker inspect --format='{{json .State.Health}}' valhalla_web
```

### Zero-Downtime Blue/Green Management (`scripts/manage.sh`)

For zero-downtime VPS updates and operations, use `scripts/manage.sh` (`chmod +x scripts/manage.sh`):

```bash
# Inspect active Blue/Green slot, Nginx upstream target, DB/Alembic revision, and /health/db
./scripts/manage.sh status

# Zero-downtime Blue/Green update:
# 1. Pre-update backup -> git pull -> build new image -> run alembic upgrade head
# 2. Start standby slot (blue:8001 <-> green:8002) and verify /health/db for up to 35s
# 3. Atomically switch /etc/nginx/snippets/valhalla-upstream.conf, validate (nginx -t), reload Nginx
# 4. Drain 5s for in-flight requests, then stop and remove the old slot container
./scripts/manage.sh update
./scripts/manage.sh update --skip-backup   # skip pre-update backup if you just took one

# Instant rollback to previous image/slot if an issue appears after deploy
./scripts/manage.sh rollback

# Stack lifecycle & logs
./scripts/manage.sh start
./scripts/manage.sh stop
./scripts/manage.sh restart
./scripts/manage.sh logs
```

### Safe Application Update Workflow
```bash
# 1. Create a database backup BEFORE updating
mkdir -p backups
docker compose exec -T db pg_dump -U postgres -d valhalla_db -F c -b -v -f /var/lib/postgresql/backups/pre_update_$(date +%Y%m%d_%H%M%S).dump

# 2. Pull latest code
git pull origin main

# 3. Rebuild and restart containers (auto-migrates schema if AUTO_MIGRATE=true)
docker compose up -d --build

# 4. Verify deployment health
docker compose ps
curl -f http://127.0.0.1:8000/health/db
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

## 6. Pre-Launch Full Test Verification (Docker + PostgreSQL 16)

Before going live on the Linux VPS, run the entire pytest suite (including all `TestClient` route tests and `test_postgres_integration.py` against real PostgreSQL 16):

```bash
chmod +x scripts/run_docker_tests.sh
./scripts/run_docker_tests.sh
```

This starts `db`, waits for PostgreSQL readiness, builds `web`, mounts `./tests` read-only into a disposable container, and runs `pytest -q` against `postgres:16-alpine`.
