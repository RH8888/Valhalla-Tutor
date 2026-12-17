#!/bin/sh
set -e

if [ -d "${DATA_DIR:-/app/data}/.restore-in-progress" ]; then
    echo "Restore incomplete. Finish recovery with scripts/restore.sh --resume before starting web." >&2
    exit 1
fi

if [ -d "${DATA_DIR:-/app/data}/.deploy-migration-in-progress" ]; then
    echo "Deployment migration incomplete. Inspect database state and complete recovery before starting web." >&2
    exit 1
fi

# Ensure runtime and uploads directories exist
mkdir -p "${DATA_DIR:-/app/data}" "${UPLOAD_DIR:-/app/uploads}/practice_booklets" "${UPLOAD_DIR:-/app/uploads}/report_cards"

PYTHON_BIN="${PYTHON_BIN:-python}"
if ! command -v "$PYTHON_BIN" >/dev/null 2>&1; then
    PYTHON_BIN="python3"
fi

# Clear any stale maintenance lock left over from an unclean container shutdown
"$PYTHON_BIN" -c "
from app.core.db_runtime import clear_migration_lock
clear_migration_lock()
" 2>/dev/null || true

# Resolve effective database target (runtime override first, then .env / env vars)
DB_TARGET_DESC="$("$PYTHON_BIN" -c "
from app.core.db_runtime import get_effective_db_info
info = get_effective_db_info(include_secrets=False)
print(f'{info.host}:{info.port}/{info.dbname} (mode={info.mode}, source={info.source}, sslmode={info.sslmode})')
" 2>/dev/null || echo "${POSTGRES_SERVER:-db}:${POSTGRES_PORT:-5432}")"

echo "Verifying database connectivity at $DB_TARGET_DESC..."
MAX_RETRIES=${DB_WAIT_RETRIES:-30}
COUNT=0
until "$PYTHON_BIN" -c "
import sys, psycopg2
from app.core.db_runtime import get_effective_db_info
try:
    info = get_effective_db_info(include_secrets=True)
    conn = psycopg2.connect(
        host=info.host,
        port=int(info.port),
        user=info.user,
        password=info.password or '',
        dbname=info.dbname,
        sslmode=info.sslmode,
        connect_timeout=3,
    )
    conn.close()
    sys.exit(0)
except Exception:
    sys.exit(1)
" 2>/dev/null; do
    COUNT=$((COUNT + 1))
    if [ "$COUNT" -ge "$MAX_RETRIES" ]; then
        echo "Error: Timed out waiting for database at $DB_TARGET_DESC." >&2
        exit 1
    fi
    echo "Database is not ready yet (attempt $COUNT/$MAX_RETRIES). Waiting 1s..."
    sleep 1
done
echo "Database connection established successfully."

# Run database migrations only when explicitly enabled (production deploys run migrations once via manage.sh)
if [ "${AUTO_MIGRATE:-false}" = "true" ]; then
    echo "Executing database migrations (alembic upgrade head)..."
    alembic upgrade head
    echo "Database migrations completed."
else
    echo "AUTO_MIGRATE is disabled. Skipping automatic database migrations."
fi

# Verify schema compatibility before serving traffic unless explicitly skipped
if [ "${SKIP_SCHEMA_CHECK:-false}" != "true" ]; then
    echo "Verifying database schema compatibility..."
    "$PYTHON_BIN" -m app.cli check-schema
fi

# Set default web worker concurrency and explicit trusted proxy list for Uvicorn
export WEB_CONCURRENCY="${WEB_CONCURRENCY:-1}"
export FORWARDED_ALLOW_IPS="${FORWARDED_ALLOW_IPS:-${TRUSTED_PROXIES:-127.0.0.1,::1,172.16.0.0/12,10.0.0.0/8}}"

# Hand over to the primary command (e.g. uvicorn)
exec "$@"
