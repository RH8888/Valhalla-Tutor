#!/bin/sh
set -e

if [ -d "${DATA_DIR:-/app/data}/.restore-in-progress" ]; then
    echo "Restore incomplete. Finish recovery with scripts/restore.sh --resume before starting web." >&2
    exit 1
fi

# Ensure runtime and uploads directories exist
mkdir -p /app/data /app/uploads/practice_booklets /app/uploads/report_cards

# Clear any stale maintenance lock left over from an unclean container shutdown
python -c "
from app.core.db_runtime import clear_migration_lock
clear_migration_lock()
" 2>/dev/null || true

# Resolve effective database target (runtime override first, then .env / env vars)
DB_TARGET_DESC="$(python -c "
from app.core.db_runtime import get_effective_db_info
info = get_effective_db_info(include_secrets=False)
print(f'{info.host}:{info.port}/{info.dbname} (mode={info.mode}, source={info.source}, sslmode={info.sslmode})')
" 2>/dev/null || echo "${POSTGRES_SERVER:-db}:${POSTGRES_PORT:-5432}")"

echo "Verifying database connectivity at $DB_TARGET_DESC..."
MAX_RETRIES=${DB_WAIT_RETRIES:-30}
COUNT=0
until python -c "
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

# Run database migrations if AUTO_MIGRATE is not explicitly disabled
if [ "${AUTO_MIGRATE:-true}" = "true" ]; then
    echo "Executing database migrations (alembic upgrade head)..."
    alembic upgrade head
    echo "Database migrations completed."
else
    echo "AUTO_MIGRATE is disabled. Skipping automatic database migrations."
fi

# Set default web worker concurrency if unset
export WEB_CONCURRENCY="${WEB_CONCURRENCY:-2}"

# Hand over to the primary command (e.g. uvicorn)
exec "$@"
