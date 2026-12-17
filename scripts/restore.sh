#!/usr/bin/env bash
set -Eeuo pipefail
umask 077

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"

COMPOSE_FILE="${COMPOSE_FILE:-$PROJECT_ROOT/docker-compose.yml}"
ENV_FILE="${ENV_FILE:-$PROJECT_ROOT/.env}"
PASSPHRASE_FILE="${BACKUP_PASSPHRASE_FILE:-}"
AGE_IDENTITY_FILE="${BACKUP_AGE_IDENTITY_FILE:-}"
RESUME=0
AUTO_YES=0
DRY_RUN=0
RESTORE_DB=1
RESTORE_UPLOADS=1
SKIP_HEALTH=0
BACKUP_FILE=""

usage() {
    cat <<'EOF'
Usage: restore.sh [OPTIONS] <backup_file_or_part001_or_dir>

Verify and safely restore a Valhalla Tutor backup (.tar.gz.age, .tar.gz.enc, .tar.gz,
a .part001 multi-part file, or a directory containing .part001..partNNN files).

Options:
  --yes, -y               Skip interactive confirmation prompt (for automation)
  --dry-run               Verify backup integrity, checksums, and dump contents without modifying live data
  --identity-file FILE    Read the age recovery identity from FILE
  --resume                Retry an interrupted restore with the same verified backup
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
        --identity-file)
            AGE_IDENTITY_FILE="${2:?Missing identity file}"
            shift 2
            ;;
        --resume)
            RESUME=1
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

command -v python3 >/dev/null 2>&1 || die "python3 is required"
command -v gzip >/dev/null 2>&1 || die "gzip is required"
command -v sha256sum >/dev/null 2>&1 || die "sha256sum is required"

require_compose() {
    command -v docker >/dev/null 2>&1 || die "docker is required"
    docker compose version >/dev/null 2>&1 || die "docker compose plugin is required"
}

dc() {
    docker compose --project-directory "$PROJECT_ROOT" -f "$COMPOSE_FILE" --profile '*' "$@"
}

run_helper() {
    dc run --rm -T --no-deps --entrypoint "" "$HELPER_SERVICE" "$@"
}

get_running_writers() {
    local service listing
    listing="$(dc ps --status running --status restarting --status paused --services)" || return 1
    while IFS= read -r service; do
        case "$service" in
            web_blue|web_green|web) printf '%s\n' "$service" ;;
        esac
    done <<< "$listing"
}

select_helper() {
    local configured service
    configured="$(dc config --services)" || return 1
    case "${RUNNING_WRITERS%%$'\n'*}" in
        web_blue|web_green|web) printf '%s\n' "${RUNNING_WRITERS%%$'\n'*}"; return ;;
    esac
    for service in web_blue web_green web; do
        if grep -qx "$service" <<< "$configured"; then
            printf '%s\n' "$service"
            return
        fi
    done
    return 1
}

WORK_DIR="$(mktemp -d)"
cleanup() {
    if [[ -d "$WORK_DIR" ]]; then
        rm -rf "$WORK_DIR"
    fi
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

BUNDLE_PATH="$WORK_DIR/bundle.tar.gz"
SOURCE_ARCHIVE="$BACKUP_FILE"
BASE_ARCHIVE_NAME="$(basename "$BACKUP_FILE")"

if [[ -d "$BACKUP_FILE" || "$BACKUP_FILE" =~ \.part[0-9]{3,}$ ]]; then
    PART_LIST=()
    BASE_PREFIX=""
    if [[ -d "$BACKUP_FILE" ]]; then
        mapfile -t PART_LIST < <(
            LC_ALL=C find "$BACKUP_FILE" -maxdepth 1 -type f -name '*.part[0-9][0-9][0-9]*' | sort -V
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
            LC_ALL=C find "$BASE_DIR" -maxdepth 1 -type f -name "${BASE_PREFIX}.part[0-9][0-9][0-9]*" | sort -V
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

if [[ "$BASE_ARCHIVE_NAME" == *.age ]]; then
    command -v age >/dev/null 2>&1 || die "age is required for .age backups"
    [[ -n "$AGE_IDENTITY_FILE" && -r "$AGE_IDENTITY_FILE" ]] || die "Provide a readable age identity file"
    log "Decrypting age backup archive..."
    age --decrypt --identity "$AGE_IDENTITY_FILE" "$SOURCE_ARCHIVE" > "$WORK_DIR/decrypted" \
        || die "age decryption failed"
    SOURCE_ARCHIVE="$WORK_DIR/decrypted"
    BASE_ARCHIVE_NAME="${BASE_ARCHIVE_NAME%.age}"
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
EXTRACTED_DIR="$WORK_DIR/extracted"
python3 "$SCRIPT_DIR/verify_backup.py" "$BUNDLE_PATH" "$EXTRACTED_DIR" \
    || die "Archive validation failed before touching the database or uploads"

# Dry runs need a compatible pg_restore tool, but no database connection.
if command -v pg_restore >/dev/null 2>&1 &&
    pg_restore --exit-on-error --file=/dev/null < "$EXTRACTED_DIR/db.dump" 2>/dev/null; then
    log "Database dump verified using host pg_restore."
else
    require_compose
    RUNNING_WRITERS="$(get_running_writers)" || die "Cannot determine running application services"
    HELPER_SERVICE="$(select_helper)" || die "Cannot locate a Compose application service"
    run_helper python -c "
import subprocess, sys
from app.core.db_runtime import select_pg_tool_for_server
pg_restore_bin, _, err = select_pg_tool_for_server('pg_restore', None)
if err or not pg_restore_bin:
    sys.exit(err or 'pg_restore not found')
subprocess.run([pg_restore_bin, '--exit-on-error', '--file=/dev/null'], check=True)
" < "$EXTRACTED_DIR/db.dump" >/dev/null || die "db.dump failed pg_restore verification"
fi

if [[ "$DRY_RUN" -eq 1 ]]; then
    log "Dry-run verification PASSED. No database or uploaded files were modified."
    exit 0
fi

# Serialize restore commands on this host. The volume marker survives an
# interruption and blocks normal startup even after this host lock is released.
require_compose
command -v flock >/dev/null 2>&1 || die "flock is required"
exec 9<"$COMPOSE_FILE"
flock -n -x 9 || die "Another restore is running"
RUNNING_WRITERS="$(get_running_writers)" || die "Cannot determine running application services"
HELPER_SERVICE="$(select_helper)" || die "Cannot locate a Compose application service"
TARGET_SCRIPT="
from app.core.db_runtime import get_effective_db_info
info = get_effective_db_info(include_secrets=False)
print(f'{info.mode}|{info.host}:{info.port}/{info.dbname}')
"
ACTIVE_DB_DESC="$(run_helper python -c "$TARGET_SCRIPT")" || die "Cannot resolve the effective database"
ACTIVE_DB_MODE="${ACTIVE_DB_DESC%%|*}"
ACTIVE_DB_TARGET="${ACTIVE_DB_DESC#*|}"
if [[ "$ACTIVE_DB_MODE" == "local" ]]; then
    dc up -d --wait --wait-timeout 60 db || die "Cannot start local PostgreSQL"
fi

run_helper python -c "
import psycopg2
from app.core.db_runtime import get_effective_db_info
info = get_effective_db_info(include_secrets=True)
conn = psycopg2.connect(
    host=info.host, port=int(info.port), user=info.user, password=info.password or '',
    dbname=info.dbname, sslmode=info.sslmode, connect_timeout=5,
)
conn.close()
" >/dev/null 2>&1 || die "Active PostgreSQL database ($ACTIVE_DB_TARGET) is not reachable"

if [[ "$AUTO_YES" -ne 1 ]]; then
    echo ""
    echo "WARNING: This will overwrite live data in database '$ACTIVE_DB_TARGET' and/or '/app/uploads'."
    read -r -p "Type 'RESTORE' to continue: " CONFIRM
    if [[ "$CONFIRM" != "RESTORE" ]]; then
        die "Restore cancelled by operator"
    fi
fi

BUNDLE_HASH="$(sha256sum "$BUNDLE_PATH" | awk '{print $1}')"
# Resume only the same data and scope. Remember which slots were running before
# the first attempt so an interrupted restore can bring back the same topology.
RESTART_WRITERS="$(run_helper sh -eu -c '
    marker="${DATA_DIR}/.restore-in-progress"
    if [ "$1" = 1 ]; then
        test "$(cat "$marker/backup")" = "$2" || exit 1
    else
        mkdir "$marker" || exit 1
        printf "%s\n" "$3" > "$marker/services"
        printf "%s\n" "$2" > "$marker/backup"
    fi
    cat "$marker/services"
' sh "$RESUME" "$BUNDLE_HASH:$RESTORE_DB:$RESTORE_UPLOADS:$ACTIVE_DB_DESC" "$RUNNING_WRITERS")" \
    || die "Restore marker exists or does not match this backup, target and scope. See the recovery runbook."

log "Stopping all running application writers before restoration..."
if [[ -n "$RUNNING_WRITERS" ]]; then
    mapfile -t writers <<< "$RUNNING_WRITERS"
    dc stop "${writers[@]}" || die "Failed to stop all application writers"
fi
WRITERS_AFTER_STOP="$(get_running_writers)" || die "Cannot verify that all writers stopped"
[[ -z "$WRITERS_AFTER_STOP" ]] || die "Application writers are still running"
[[ "$(run_helper python -c "$TARGET_SCRIPT")" == "$ACTIVE_DB_DESC" ]] || die "Effective database target changed during restore"

if [[ "$RESTORE_UPLOADS" -eq 1 ]]; then
    run_helper sh -eu -c '
        upload_dir="${UPLOAD_DIR:-/app/uploads}"
        test "$upload_dir" != /
        test "$upload_dir" = "$(realpath -e -- "$upload_dir")"
        case "$DATA_DIR/" in "$upload_dir/"*) exit 1 ;; esac
        test -d "$upload_dir" && test -w "$upload_dir"
    ' || die "Upload volume path is unsafe or unwritable"
fi

if [[ "$RESTORE_DB" -eq 1 ]]; then
    log "Restoring PostgreSQL database '$ACTIVE_DB_TARGET' in a single transaction..."
    run_helper python -c "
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
    stderr=subprocess.DEVNULL,
    check=True,
)
" < "$EXTRACTED_DIR/db.dump" || die "PostgreSQL restore failed. Application writers remain stopped."
    log "Database restore completed."
fi

if [[ "$RESTORE_UPLOADS" -eq 1 ]]; then
    log "Restoring uploaded files into uploads_data volume..."
    run_helper sh -c '
        set -eu
        umask 077
        upload_dir="${UPLOAD_DIR:-/app/uploads}"
        STAGE="$(mktemp -d "$upload_dir/.restore-stage.XXXXXX")"
        python -c "
import sys, tarfile
with tarfile.open(fileobj=sys.stdin.buffer, mode=\"r|gz\") as archive:
    archive.extractall(sys.argv[1], filter=\"data\")
" "$STAGE"
        test -d "$STAGE/uploads"
        find "$upload_dir" -mindepth 1 -maxdepth 1 ! -name "${STAGE##*/}" -exec rm -rf {} +
        find "$STAGE/uploads" -mindepth 1 -maxdepth 1 -exec mv -t "$upload_dir" -- {} +
        rmdir "$STAGE/uploads" "$STAGE"
    ' < "$EXTRACTED_DIR/uploads.tar.gz"
    log "Uploaded files restore completed."
fi

# Only after all requested data has been installed may web start again.
run_helper sh -eu -c '
    marker="${DATA_DIR}/.restore-in-progress"
    rm "$marker/backup" "$marker/services"
    rmdir "$marker"
' || die "Could not clear the restore marker"

if [[ -n "$RESTART_WRITERS" ]]; then
    mapfile -t writers <<< "$RESTART_WRITERS"
    for service in "${writers[@]}"; do
        case "$service" in web_blue|web_green|web) ;; *) die "Invalid writer in restore marker" ;; esac
    done
    dc start "${writers[@]}" || die "Data restored, but the original application services failed to start"
    if [[ "$SKIP_HEALTH" -eq 0 ]]; then
        for service in "${writers[@]}"; do
            HEALTHY=0
            for _ in $(seq 1 30); do
                if dc exec -T "$service" curl -fsS http://localhost:8000/health/db >/dev/null 2>&1; then
                    HEALTHY=1
                    break
                fi
                sleep 2
            done
            [[ "$HEALTHY" -eq 1 ]] || die "Data restored, but $service failed /health/db"
        done
    fi
fi

log "Restore workflow completed successfully."
