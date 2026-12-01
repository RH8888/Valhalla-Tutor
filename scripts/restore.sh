#!/usr/bin/env bash
set -Eeuo pipefail
umask 077

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"

COMPOSE_FILE="${COMPOSE_FILE:-$PROJECT_ROOT/docker-compose.yml}"
ENV_FILE="${ENV_FILE:-$PROJECT_ROOT/.env}"
PASSPHRASE_FILE="${BACKUP_PASSPHRASE_FILE:-}"
AUTO_YES=0
DRY_RUN=0
RESTORE_DB=1
RESTORE_UPLOADS=1
SKIP_HEALTH=0
BACKUP_FILE=""

usage() {
    cat <<'EOF'
Usage: restore.sh [OPTIONS] <backup_file_or_part001_or_dir>

Verify and safely restore a Valhalla Tutor backup (.tar.gz, .tar.gz.enc,
a .part001 multi-part file, or a directory containing .part001..partNNN files).

Options:
  --yes, -y               Skip interactive confirmation prompt (for automation)
  --dry-run               Verify backup integrity, checksums, and dump contents without modifying live data
  --passphrase-file FILE  Read decryption passphrase from FILE (or set BACKUP_ENCRYPTION_KEY)
  --db-only               Restore only the PostgreSQL database
  --uploads-only          Restore only the uploaded files volume
  --skip-health-check     Skip post-restore /health/db verification
  --compose-file FILE     Path to docker-compose.yml (default: ./docker-compose.yml)
  -h, --help              Show this help message
EOF
}

while [[ $# -gt 0 ]]; do
    case "$1" in
        --yes|-y)
            AUTO_YES=1
            shift
            ;;
        --dry-run)
            DRY_RUN=1
            shift
            ;;
        --passphrase-file)
            PASSPHRASE_FILE="$2"
            shift 2
            ;;
        --db-only)
            RESTORE_DB=1
            RESTORE_UPLOADS=0
            shift
            ;;
        --uploads-only)
            RESTORE_DB=0
            RESTORE_UPLOADS=1
            shift
            ;;
        --skip-health-check)
            SKIP_HEALTH=1
            shift
            ;;
        --compose-file)
            COMPOSE_FILE="$2"
            shift 2
            ;;
        -h|--help)
            usage
            exit 0
            ;;
        -*)
            echo "Error: Unknown option '$1'" >&2
            usage >&2
            exit 1
            ;;
        *)
            [[ -z "$BACKUP_FILE" ]] || { echo "Error: Multiple backup files specified" >&2; exit 1; }
            BACKUP_FILE="$1"
            shift
            ;;
    esac
done

log() {
    echo "[$(date -u '+%Y-%m-%dT%H:%M:%SZ')] $*"
}

die() {
    echo "[$(date -u '+%Y-%m-%dT%H:%M:%SZ')] ERROR: $*" >&2
    exit 1
}

[[ -n "$BACKUP_FILE" ]] || { usage >&2; exit 1; }
[[ -e "$BACKUP_FILE" ]] || die "Backup path not found: $BACKUP_FILE"
if [[ -f "$BACKUP_FILE" ]]; then
    [[ -r "$BACKUP_FILE" ]] || die "Backup file not readable: $BACKUP_FILE"
elif [[ -d "$BACKUP_FILE" ]]; then
    [[ -r "$BACKUP_FILE" && -x "$BACKUP_FILE" ]] || die "Backup directory not accessible: $BACKUP_FILE"
else
    die "Unsupported backup path: $BACKUP_FILE"
fi

if [[ -f "$ENV_FILE" ]]; then
    set -a
    # shellcheck disable=SC1090
    source "$ENV_FILE"
    set +a
fi

POSTGRES_USER="${POSTGRES_USER:-postgres}"
POSTGRES_DB="${POSTGRES_DB:-valhalla_db}"

command -v docker >/dev/null 2>&1 || die "docker is required"
command -v tar >/dev/null 2>&1 || die "tar is required"
command -v gzip >/dev/null 2>&1 || die "gzip is required"
command -v sha256sum >/dev/null 2>&1 || die "sha256sum is required"
docker compose version >/dev/null 2>&1 || die "docker compose plugin is required"

dc() {
    docker compose --project-directory "$PROJECT_ROOT" -f "$COMPOSE_FILE" "$@"
}

run_web_py() {
    if dc ps --status running --services 2>/dev/null | grep -qx "web"; then
        dc exec -T web python "$@"
    else
        dc run --rm -T --no-deps --entrypoint "" web python "$@"
    fi
}

WORK_DIR="$(mktemp -d)"
cleanup() {
    if [[ -d "$WORK_DIR" ]]; then
        rm -rf "$WORK_DIR"
    fi
}
trap cleanup EXIT ERR INT TERM

BUNDLE_PATH="$WORK_DIR/bundle.tar.gz"
SOURCE_ARCHIVE="$BACKUP_FILE"
BASE_ARCHIVE_NAME="$(basename "$BACKUP_FILE")"

if [[ -d "$BACKUP_FILE" || "$BACKUP_FILE" =~ \.part[0-9]{3,}$ ]]; then
    PART_LIST=()
    BASE_PREFIX=""
    if [[ -d "$BACKUP_FILE" ]]; then
        mapfile -t PART_LIST < <(
            LC_ALL=C find "$BACKUP_FILE" -maxdepth 1 -type f -name '*.part[0-9][0-9][0-9]*' | sort
        )
        [[ "${#PART_LIST[@]}" -gt 0 ]] || die "No multi-part backup files (*.part001...) found in directory: $BACKUP_FILE"
        FIRST_NAME="$(basename "${PART_LIST[0]}")"
        BASE_PREFIX="${FIRST_NAME%.part*}"
        BASE_DIR="$BACKUP_FILE"
    else
        PART_FILE_NAME="$(basename "$BACKUP_FILE")"
        BASE_PREFIX="${PART_FILE_NAME%.part*}"
        BASE_DIR="$(dirname "$BACKUP_FILE")"
        mapfile -t PART_LIST < <(
            LC_ALL=C find "$BASE_DIR" -maxdepth 1 -type f -name "${BASE_PREFIX}.part[0-9][0-9][0-9]*" | sort
        )
        [[ "${#PART_LIST[@]}" -gt 0 ]] || die "No matching multi-part files found for prefix: $BASE_PREFIX"
    fi

    EXPECTED_IDX=1
    for part in "${PART_LIST[@]}"; do
        part_base="$(basename "$part")"
        part_prefix="${part_base%.part*}"
        [[ "$part_prefix" == "$BASE_PREFIX" ]] || die "Mixed backup prefixes found in directory ($part_prefix != $BASE_PREFIX)"
        part_num_str="${part_base##*.part}"
        [[ "$part_num_str" =~ ^[0-9]+$ ]] || die "Invalid part suffix on file: $part_base"
        part_num=$((10#$part_num_str))
        if [[ "$part_num" -ne "$EXPECTED_IDX" ]]; then
            die "Missing backup part $(printf '%03d' "$EXPECTED_IDX") before $part_base"
        fi
        EXPECTED_IDX=$((EXPECTED_IDX + 1))
    done

    REASSEMBLED_PATH="$WORK_DIR/$BASE_PREFIX"
    log "Reassembling ${#PART_LIST[@]} multi-part archive segments into $BASE_PREFIX..."
    cat "${PART_LIST[@]}" > "$REASSEMBLED_PATH"
    chmod 600 "$REASSEMBLED_PATH" 2>/dev/null || true
    REASSEMBLED_SHA="$(sha256sum "$REASSEMBLED_PATH" | awk '{print $1}')"
    log "Reassembled archive SHA-256: $REASSEMBLED_SHA"
    SOURCE_ARCHIVE="$REASSEMBLED_PATH"
    BASE_ARCHIVE_NAME="$BASE_PREFIX"
fi

if [[ "$BASE_ARCHIVE_NAME" == *.enc ]]; then
    command -v openssl >/dev/null 2>&1 || die "openssl is required to decrypt .enc backups"
    log "Decrypting backup archive..."
    if [[ -n "$PASSPHRASE_FILE" ]]; then
        [[ -r "$PASSPHRASE_FILE" ]] || die "Passphrase file not readable: $PASSPHRASE_FILE"
        openssl enc -d -aes-256-cbc -pbkdf2 -iter 100000 \
            -in "$SOURCE_ARCHIVE" -out "$BUNDLE_PATH" -pass "file:$PASSPHRASE_FILE" \
            || die "Decryption failed (check passphrase)"
    elif [[ -n "${BACKUP_ENCRYPTION_KEY:-}" ]]; then
        openssl enc -d -aes-256-cbc -pbkdf2 -iter 100000 \
            -in "$SOURCE_ARCHIVE" -out "$BUNDLE_PATH" -pass env:BACKUP_ENCRYPTION_KEY \
            || die "Decryption failed (check BACKUP_ENCRYPTION_KEY)"
    else
        die "Encrypted backup requires BACKUP_ENCRYPTION_KEY or --passphrase-file"
    fi
else
    cp "$SOURCE_ARCHIVE" "$BUNDLE_PATH"
fi

log "Verifying bundle archive integrity..."
gzip -t "$BUNDLE_PATH" || die "Backup bundle failed gzip integrity check"
mkdir -p "$WORK_DIR/extracted"
tar -xzf "$BUNDLE_PATH" -C "$WORK_DIR/extracted" || die "Failed to extract backup bundle"

EXTRACTED_DIR="$WORK_DIR/extracted"
[[ -f "$EXTRACTED_DIR/SHA256SUMS" ]] || die "Missing SHA256SUMS in backup bundle"
[[ -f "$EXTRACTED_DIR/db.dump" ]] || die "Missing db.dump in backup bundle"
[[ -f "$EXTRACTED_DIR/uploads.tar.gz" ]] || die "Missing uploads.tar.gz in backup bundle"

log "Verifying SHA-256 checksums..."
(
    cd "$EXTRACTED_DIR"
    sha256sum -c SHA256SUMS >/dev/null
) || die "SHA-256 checksum verification failed; aborting without touching live data"

ACTIVE_DB_MODE="$(run_web_py -c "
from app.core.db_runtime import get_effective_db_info
print(get_effective_db_info(include_secrets=False).mode)
" 2>/dev/null || echo "local")"

if [[ "$ACTIVE_DB_MODE" == "local" ]] && dc config --services 2>/dev/null | grep -qx "db"; then
    if ! dc ps --status running --services 2>/dev/null | grep -qx "db"; then
        log "Starting local PostgreSQL container ('db')..."
        dc up -d db
        for _ in $(seq 1 20); do
            if dc exec -T db pg_isready -U "$POSTGRES_USER" -d "$POSTGRES_DB" >/dev/null 2>&1; then
                break
            fi
            sleep 1
        done
    fi
fi

ACTIVE_DB_DESC="$(run_web_py -c "
from app.core.db_runtime import get_effective_db_info
info = get_effective_db_info(include_secrets=False)
print(f'{info.dbname}|{info.host}:{info.port}/{info.dbname}')
" 2>/dev/null || echo "${POSTGRES_DB}|${POSTGRES_SERVER:-db}:${POSTGRES_PORT:-5432}/${POSTGRES_DB}")"
ACTIVE_DB_NAME="${ACTIVE_DB_DESC%%|*}"
ACTIVE_DB_TARGET="${ACTIVE_DB_DESC#*|}"

log "Verifying target PostgreSQL readiness ($ACTIVE_DB_TARGET) and dump readability..."
run_web_py -c "
import psycopg2
from app.core.db_runtime import get_effective_db_info
info = get_effective_db_info(include_secrets=True)
conn = psycopg2.connect(
    host=info.host,
    port=int(info.port),
    user=info.user,
    password=info.password or '',
    dbname=info.dbname,
    sslmode=info.sslmode,
    connect_timeout=5,
)
conn.close()
" >/dev/null 2>&1 || die "Active PostgreSQL database ($ACTIVE_DB_TARGET) is not ready or unreachable"

run_web_py -c "
import subprocess, sys
from app.core.db_runtime import select_pg_tool_for_server
pg_restore_bin, _, err = select_pg_tool_for_server('pg_restore', None)
if err or not pg_restore_bin:
    print(err or 'pg_restore not found', file=sys.stderr)
    sys.exit(1)
subprocess.run([pg_restore_bin, '--list'], check=True)
" < "$EXTRACTED_DIR/db.dump" >/dev/null \
    || die "db.dump failed pg_restore --list verification"

log "Verifying uploads archive integrity..."
gzip -t "$EXTRACTED_DIR/uploads.tar.gz" || die "uploads.tar.gz failed gzip integrity check"
tar -tzf "$EXTRACTED_DIR/uploads.tar.gz" >/dev/null || die "uploads.tar.gz failed tar listing check"

if [[ -f "$EXTRACTED_DIR/metadata.txt" ]]; then
    log "Backup metadata:"
    sed 's/^/  /' "$EXTRACTED_DIR/metadata.txt"
fi

if [[ "$DRY_RUN" -eq 1 ]]; then
    log "Dry-run verification PASSED. No live data was modified."
    exit 0
fi

if [[ "$AUTO_YES" -ne 1 ]]; then
    echo ""
    echo "WARNING: This will overwrite live data in database '$ACTIVE_DB_NAME' ($ACTIVE_DB_TARGET) and/or '/app/uploads'."
    read -r -p "Type 'RESTORE' to continue: " CONFIRM
    if [[ "$CONFIRM" != "RESTORE" ]]; then
        die "Restore cancelled by operator"
    fi
fi

log "Stopping 'web' container to prevent concurrent writes during restore..."
dc stop web || true

if [[ "$RESTORE_DB" -eq 1 ]]; then
    log "Terminating other active connections to '$ACTIVE_DB_NAME' (best effort)..."
    run_web_py -c "
import psycopg2
from app.core.db_runtime import get_effective_db_info
info = get_effective_db_info(include_secrets=True)
try:
    conn = psycopg2.connect(
        host=info.host,
        port=int(info.port),
        user=info.user,
        password=info.password or '',
        dbname=info.dbname,
        sslmode=info.sslmode,
        connect_timeout=5,
    )
    conn.autocommit = True
    with conn.cursor() as cur:
        cur.execute('SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = current_database() AND pid <> pg_backend_pid();')
    conn.close()
except Exception as exc:
    print(f'Notice: skipped terminating some DB connections: {exc}')
"

    log "Restoring PostgreSQL database '$ACTIVE_DB_NAME' ($ACTIVE_DB_TARGET, single transaction)..."
    run_web_py -c "
import os, subprocess, sys, psycopg2
from app.core.db_runtime import get_effective_db_info, select_pg_tool_for_server
info = get_effective_db_info(include_secrets=True)
with psycopg2.connect(
    host=info.host, port=int(info.port), user=info.user,
    password=info.password or '', dbname=info.dbname, sslmode=info.sslmode, connect_timeout=5
) as conn:
    with conn.cursor() as cur:
        cur.execute(\"SELECT current_setting('server_version_num')::int\")
        ver_num = int(cur.fetchone()[0])
server_major = ver_num // 10000
pg_restore_bin, _, err = select_pg_tool_for_server('pg_restore', server_major)
if err or not pg_restore_bin:
    print(err or 'pg_restore not found', file=sys.stderr)
    sys.exit(1)
env = {**os.environ, 'PGPASSWORD': info.password or '', 'PGSSLMODE': info.sslmode}
subprocess.run(
    [
        pg_restore_bin,
        '-h', info.host,
        '-p', str(info.port),
        '-U', info.user,
        '-d', info.dbname,
        '--clean',
        '--if-exists',
        '--no-owner',
        '--no-privileges',
        '--single-transaction',
        '--exit-on-error',
    ],
    env=env,
    check=True,
)
" < "$EXTRACTED_DIR/db.dump"
    log "Database restore completed."
fi

if [[ "$RESTORE_UPLOADS" -eq 1 ]]; then
    log "Restoring uploaded files into uploads_data volume..."
    dc run --rm -T --no-deps --entrypoint "" web sh -c '
        set -eu
        STAGE="/app/uploads/.restore_tmp"
        rm -rf "$STAGE"
        mkdir -p "$STAGE"
        tar -xzf - -C "$STAGE"
        test -d "$STAGE/uploads"
        find /app/uploads -mindepth 1 -maxdepth 1 ! -name ".restore_tmp" -exec rm -rf {} +
        mkdir -p /app/uploads/practice_booklets /app/uploads/report_cards
        cp -a "$STAGE/uploads/." /app/uploads/
        rm -rf "$STAGE"
    ' < "$EXTRACTED_DIR/uploads.tar.gz"
    log "Uploaded files restore completed."
fi

log "Starting 'web' container..."
dc up -d web

if [[ "$SKIP_HEALTH" -eq 0 ]]; then
    log "Waiting for application health check (/health/db)..."
    HEALTHY=0
    for _ in $(seq 1 30); do
        if dc exec -T web curl -fsS http://localhost:8000/health/db >/dev/null 2>&1; then
            HEALTHY=1
            break
        fi
        sleep 2
    done
    [[ "$HEALTHY" -eq 1 ]] || die "Application failed /health/db check after restore"
    log "Application is healthy (/health/db returned 200 OK)."
fi

log "Restore workflow completed successfully."
