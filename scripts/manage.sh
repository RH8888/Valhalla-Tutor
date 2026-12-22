#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
COMPOSE_FILE="${COMPOSE_FILE:-$PROJECT_ROOT/docker-compose.yml}"
ENV_FILE="${ENV_FILE:-$PROJECT_ROOT/.env}"

NGINX_UPSTREAM_FILE="${NGINX_UPSTREAM_FILE:-/etc/nginx/snippets/valhalla-upstream.conf}"
ACTIVE_SLOT_FILE="${ACTIVE_SLOT_FILE:-$PROJECT_ROOT/.active_slot}"
PREVIOUS_IMAGE_FILE="${PREVIOUS_IMAGE_FILE:-$PROJECT_ROOT/.previous_web_image}"
LAST_BACKUP_FILE="${LAST_BACKUP_FILE:-$PROJECT_ROOT/.last_deploy_backup}"
DEPLOY_LOCK_FILE="${DEPLOY_LOCK_FILE:-$PROJECT_ROOT/.deploy.lock}"
WEB_IMAGE="${WEB_IMAGE:-valhalla-tutor-web:latest}"
DRAIN_SECONDS="${DRAIN_SECONDS:-5}"
HEALTH_WAIT_SECONDS="${HEALTH_WAIT_SECONDS:-45}"
HEALTH_CONSECUTIVE_SUCCESSES="${HEALTH_CONSECUTIVE_SUCCESSES:-2}"
HEALTH_POLL_INTERVAL="${HEALTH_POLL_INTERVAL:-1}"
NGINX_USE_SUDO="${NGINX_USE_SUDO:-auto}"

LAST_DEPLOY_BACKUP=""
PLAN_RAW_OUTPUT=""
PLAN_EXIT_CODE=0
PLAN_STATUS=""
PLAN_COMPATIBLE=""
PLAN_CURRENT_REVS=""
PLAN_EXPECTED_HEADS=""
PLAN_PENDING_COUNT=0
PLAN_PENDING_REVS=""
PLAN_HAS_DESTRUCTIVE=""
PLAN_DESTRUCTIVE_REVS=""

log_step() {
    printf '\n==> %s\n' "$1"
}

log_info() {
    printf '    %s\n' "$1"
}

fail() {
    printf '\nERROR: %s\n' "$1" >&2
    exit 1
}

trap 'printf "\nERROR: Command failed at line %d: %s\n" "$LINENO" "$BASH_COMMAND" >&2' ERR

read_env_var() {
    local key="$1"
    local default_val="${2:-}"
    local current_val="${!key:-}"
    if [[ -n "$current_val" ]]; then
        printf '%s' "$current_val"
        return 0
    fi
    if [[ -f "$ENV_FILE" ]]; then
        local env_val
        env_val="$(grep -E "^${key}=" "$ENV_FILE" | tail -n 1 | cut -d '=' -f 2- | tr -d '[:space:]"'\''' || true)"
        if [[ -n "$env_val" ]]; then
            printf '%s' "$env_val"
            return 0
        fi
    fi
    printf '%s' "$default_val"
}

BLUE_PORT="$(read_env_var "BLUE_PORT" "8001")"
GREEN_PORT="$(read_env_var "GREEN_PORT" "8002")"
APP_PORT="$(read_env_var "PORT" "8000")"

compose() {
    ENV_FILE="$ENV_FILE" docker compose --project-directory "$PROJECT_ROOT" --env-file "$ENV_FILE" -f "$COMPOSE_FILE" "$@"
}

run_privileged() {
    if [[ "$(id -u)" -eq 0 ]]; then
        "$@"
    elif command -v sudo >/dev/null 2>&1; then
        sudo "$@"
    else
        fail "Root privileges or sudo required to run: $*"
    fi
}

run_nginx_priv() {
    if [[ "$NGINX_USE_SUDO" == "0" ]]; then
        "$@"
    else
        run_privileged "$@"
    fi
}

acquire_deploy_lock() {
    exec 8>"$DEPLOY_LOCK_FILE"
    flock -n -x 8 || fail "Another deployment or lifecycle operation is already in progress (lock: $DEPLOY_LOCK_FILE)."
}

acquire_compose_lock() {
    exec 9<"$COMPOSE_FILE"
    flock -n -x 9 || fail "Another backup, restore, or maintenance operation holds the Compose lock ($COMPOSE_FILE)."
}

check_restore_not_running() {
    (
        exec 9<"$COMPOSE_FILE"
        flock -n -s 9
    ) || fail "A restore or maintenance operation is currently in progress."
}

slot_service() {
    case "$1" in
        blue) printf 'web_blue' ;;
        green) printf 'web_green' ;;
        legacy) printf 'web' ;;
        *) fail "Invalid slot: $1" ;;
    esac
}

slot_container() {
    case "$1" in
        blue) printf 'valhalla_web_blue' ;;
        green) printf 'valhalla_web_green' ;;
        legacy) printf 'valhalla_web' ;;
        *) fail "Invalid slot: $1" ;;
    esac
}

slot_port() {
    case "$1" in
        blue) printf '%s' "$BLUE_PORT" ;;
        green) printf '%s' "$GREEN_PORT" ;;
        legacy) printf '%s' "$APP_PORT" ;;
        *) fail "Invalid slot: $1" ;;
    esac
}

is_slot_running() {
    local slot="$1"
    local svc
    svc="$(slot_service "$slot")"
    compose --profile "$slot" ps --status running --services 2>/dev/null | grep -qx "$svc"
}

get_running_web_slots() {
    local slot
    for slot in blue green legacy; do
        if is_slot_running "$slot"; then
            printf '%s\n' "$slot"
        fi
    done
}

detect_active_slot() {
    local saved=""
    if [[ -f "$ACTIVE_SLOT_FILE" ]]; then
        saved="$(tr -d '[:space:]' < "$ACTIVE_SLOT_FILE" || true)"
    fi
    if [[ "$saved" == "blue" || "$saved" == "green" ]]; then
        if is_slot_running "$saved"; then
            printf '%s' "$saved"
            return 0
        fi
    fi
    if is_slot_running "blue"; then
        printf 'blue'
    elif is_slot_running "green"; then
        printf 'green'
    elif is_slot_running "legacy"; then
        printf 'legacy'
    else
        printf ''
    fi
}

read_saved_or_default_slot() {
    local running
    running="$(detect_active_slot)"
    if [[ -n "$running" ]]; then
        printf '%s' "$running"
        return 0
    fi
    if [[ -f "$ACTIVE_SLOT_FILE" ]]; then
        local saved
        saved="$(tr -d '[:space:]' < "$ACTIVE_SLOT_FILE" || true)"
        if [[ "$saved" == "blue" || "$saved" == "green" ]]; then
            printf '%s' "$saved"
            return 0
        fi
    fi
    printf 'blue'
}

has_local_db_profile() {
    compose config --services 2>/dev/null | grep -qx "db"
}

run_helper_in_slot() {
    local slot="$1"
    shift
    local svc
    svc="$(slot_service "$slot")"
    compose --profile "$slot" run --rm -T --no-deps --entrypoint "" -e AUTO_MIGRATE=false "$svc" "$@"
}

run_web_py() {
    local active_slot svc
    active_slot="$(detect_active_slot)"
    if [[ -n "$active_slot" ]]; then
        svc="$(slot_service "$active_slot")"
        compose --profile "$active_slot" exec -T "$svc" python "$@"
    else
        run_helper_in_slot "blue" python "$@"
    fi
}

active_db_is_external() {
    run_web_py -c "
from app.core.db_runtime import get_effective_db_info
info = get_effective_db_info(include_secrets=False)
raise SystemExit(0 if info.mode == 'external' else 1)
" >/dev/null 2>&1
}

require_prereqs() {
    command -v docker >/dev/null 2>&1 || fail "docker is not installed or not in PATH."
    docker compose version >/dev/null 2>&1 || fail "docker compose plugin is not available."
    command -v flock >/dev/null 2>&1 || fail "flock is required."
    [[ -f "$COMPOSE_FILE" ]] || fail "Compose file not found: $COMPOSE_FILE"
}

assert_no_incomplete_markers() {
    local slot="${1:-blue}"
    run_helper_in_slot "$slot" sh -eu -c '
        data_dir="${DATA_DIR:-/app/data}"
        if [ -d "$data_dir/.restore-in-progress" ]; then
            echo "Restore incomplete (.restore-in-progress present). Finish with scripts/restore.sh --resume." >&2
            exit 1
        fi
        if [ -d "$data_dir/.deploy-migration-in-progress" ]; then
            echo "Previous deployment migration incomplete (.deploy-migration-in-progress present). Inspect DB/backup state before continuing." >&2
            exit 1
        fi
    ' || fail "Incomplete restore or deployment migration marker detected; refusing to proceed."
}

set_deploy_migration_marker() {
    local slot="$1"
    local detail="$2"
    run_helper_in_slot "$slot" sh -eu -c '
        data_dir="${DATA_DIR:-/app/data}"
        mkdir -p "$data_dir/.deploy-migration-in-progress"
        printf "%s\n" "$1" > "$data_dir/.deploy-migration-in-progress/info"
    ' sh "$detail"
}

clear_deploy_migration_marker() {
    local slot="$1"
    run_helper_in_slot "$slot" sh -eu -c '
        marker="${DATA_DIR:-/app/data}/.deploy-migration-in-progress"
        rm -f "$marker/info"
        rmdir "$marker" 2>/dev/null || rm -rf "$marker"
    '
}

wait_for_db() {
    if active_db_is_external; then
        log_step "External active database detected (skipping local 'db' container startup)"
    elif has_local_db_profile; then
        log_step "Ensuring local PostgreSQL container (db) is running and healthy"
        compose up -d db

        local pg_user pg_db
        pg_user="$(read_env_var "POSTGRES_USER" "postgres")"
        pg_db="$(read_env_var "POSTGRES_DB" "valhalla_db")"

        local local_ready=0
        for _ in $(seq 1 30); do
            if compose exec -T db pg_isready -U "$pg_user" -d "$pg_db" >/dev/null 2>&1; then
                log_info "Local PostgreSQL container is ready."
                local_ready=1
                break
            fi
            sleep 2
        done
        if [[ "$local_ready" -ne 1 ]]; then
            fail "Local PostgreSQL container did not become ready within 60 seconds."
        fi
    else
        log_step "External database mode detected (local-db profile inactive)"
    fi

    log_step "Verifying active database connectivity"
    for _ in $(seq 1 15); do
        if run_web_py -c "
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
        connect_timeout=5,
    )
    conn.close()
    sys.exit(0)
except Exception:
    sys.exit(1)
" >/dev/null 2>&1; then
            log_info "Active database is reachable."
            return 0
        fi
        sleep 2
    done

    fail "Active database did not become reachable within 30 seconds."
}

_probe_http_code() {
    local slot="$1"
    local svc="$2"
    local port="$3"
    local path="$4"
    if command -v curl >/dev/null 2>&1; then
        curl -sS -o /dev/null -w '%{http_code}' --max-time 3 "http://127.0.0.1:${port}${path}" 2>/dev/null || printf '000'
    else
        if compose --profile "$slot" exec -T "$svc" curl -fsS --max-time 3 "http://localhost:8000${path}" >/dev/null 2>&1; then
            printf '200'
        else
            printf '503'
        fi
    fi
}

wait_for_slot_health() {
    local slot="$1"
    local max_wait="${2:-$HEALTH_WAIT_SECONDS}"
    local allow_legacy_fallback="${3:-0}"
    local svc container port ready_url streak=0 needed="$HEALTH_CONSECUTIVE_SUCCESSES"
    svc="$(slot_service "$slot")"
    container="$(slot_container "$slot")"
    port="$(slot_port "$slot")"
    ready_url="http://127.0.0.1:${port}/health/ready"

    log_step "Verifying readiness of slot '$slot' ($ready_url, timeout ${max_wait}s, required consecutive=$needed)"
    for _ in $(seq 1 "$max_wait"); do
        local cstate=""
        cstate="$(docker inspect -f '{{.State.Status}}' "$container" 2>/dev/null || true)"
        if [[ "$cstate" == "exited" || "$cstate" == "dead" ]]; then
            printf '\nContainer %s entered state "%s" during startup.\n' "$container" "$cstate" >&2
            compose --profile "$slot" logs --tail=40 "$svc" >&2 || true
            return 1
        fi

        local code
        code="$(_probe_http_code "$slot" "$svc" "$port" "/health/ready")"
        if [[ "$code" == "404" && "$allow_legacy_fallback" -eq 1 ]]; then
            code="$(_probe_http_code "$slot" "$svc" "$port" "/health/db")"
        fi

        if [[ "$code" == "200" ]]; then
            streak=$((streak + 1))
            if [[ "$streak" -ge "$needed" ]]; then
                log_info "Slot '$slot' passed $needed consecutive readiness checks on port $port."
                return 0
            fi
        else
            streak=0
        fi
        sleep "$HEALTH_POLL_INTERVAL"
    done

    printf '\nRecent %s logs (last 40 lines):\n' "$svc" >&2
    compose --profile "$slot" logs --tail=40 "$svc" >&2 || true
    return 1
}

stop_and_remove_slot() {
    local slot="$1"
    local svc
    svc="$(slot_service "$slot")"
    compose --profile "$slot" stop "$svc" >/dev/null 2>&1 || true
    compose --profile "$slot" rm -f "$svc" >/dev/null 2>&1 || true
}

stop_all_web_slots() {
    local running_slots slot
    running_slots="$(get_running_web_slots || true)"
    if [[ -n "$running_slots" ]]; then
        while IFS= read -r slot; do
            [[ -n "$slot" ]] || continue
            log_info "Stopping running application slot '$slot' for maintenance window..."
            stop_and_remove_slot "$slot"
        done <<< "$running_slots"
    fi
    local remaining
    remaining="$(get_running_web_slots || true)"
    [[ -z "$remaining" ]] || fail "Failed to stop all running web slots (still running: $remaining)."
}

switch_nginx_upstream() {
    local target_port="$1"
    local upstream_dir tmp_file backup_file had_existing=0
    upstream_dir="$(dirname "$NGINX_UPSTREAM_FILE")"
    tmp_file="$(mktemp "${TMPDIR:-/tmp}/valhalla-upstream.XXXXXX")"
    backup_file="$(mktemp "${TMPDIR:-/tmp}/valhalla-upstream.bak.XXXXXX")"

    cat > "$tmp_file" <<EOF
upstream valhalla_backend {
    server 127.0.0.1:${target_port};
    keepalive 32;
}
EOF
    chmod 644 "$tmp_file"

    if ! command -v nginx >/dev/null 2>&1; then
        rm -f "$tmp_file" "$backup_file"
        fail "nginx is required to switch the upstream. Check the installation and PATH."
    fi

    run_nginx_priv mkdir -p "$upstream_dir"
    if run_nginx_priv test -f "$NGINX_UPSTREAM_FILE"; then
        had_existing=1
        run_nginx_priv cp -p "$NGINX_UPSTREAM_FILE" "$backup_file"
    fi

    run_nginx_priv mv "$tmp_file" "$NGINX_UPSTREAM_FILE"

    local -a reload=(nginx -s reload)
    if [[ "$NGINX_USE_SUDO" != "0" ]] && command -v systemctl >/dev/null 2>&1; then
        reload=(systemctl reload nginx)
    fi
    if ! run_nginx_priv nginx -t || ! run_nginx_priv "${reload[@]}"; then
        if [[ "$had_existing" -eq 1 ]]; then
            run_nginx_priv mv "$backup_file" "$NGINX_UPSTREAM_FILE" || true
        else
            run_nginx_priv rm -f "$NGINX_UPSTREAM_FILE" || true
        fi
        fail "nginx configuration test or reload failed for $NGINX_UPSTREAM_FILE; reverted upstream change."
    fi

    rm -f "$backup_file"
    log_info "Nginx upstream switched to 127.0.0.1:${target_port} and reloaded cleanly."
}

record_active_slot() {
    printf '%s\n' "$1" > "$ACTIVE_SLOT_FILE"
}

get_current_image_id() {
    if docker image inspect "$WEB_IMAGE" >/dev/null 2>&1; then
        docker image inspect -f '{{.Id}}' "$WEB_IMAGE" 2>/dev/null || true
    fi
}

save_current_image_id() {
    local img_id
    img_id="$(get_current_image_id)"
    if [[ -n "$img_id" ]]; then
        printf '%s\n' "$img_id" > "$PREVIOUS_IMAGE_FILE"
    fi
    printf '%s' "$img_id"
}

restore_image_tag() {
    local img_id="$1"
    if [[ -n "$img_id" ]] && docker image inspect "$img_id" >/dev/null 2>&1; then
        docker tag "$img_id" "$WEB_IMAGE" >/dev/null 2>&1 || true
    fi
}

run_pre_deploy_backup() {
    [[ -f "$SCRIPT_DIR/backup.sh" ]] || fail "Backup script not found: $SCRIPT_DIR/backup.sh"
    local tmp_log backup_line backup_path rc=0
    tmp_log="$(mktemp "${TMPDIR:-/tmp}/valhalla-backup-log.XXXXXX")"
    set +e
    bash "$SCRIPT_DIR/backup.sh" --no-telegram 8>&- 2>&1 | tee "$tmp_log"
    rc=${PIPESTATUS[0]}
    set -e
    if [[ "$rc" -ne 0 ]]; then
        rm -f "$tmp_log"
        return "$rc"
    fi
    backup_line="$(grep -E 'Backup created and verified:' "$tmp_log" | tail -n 1 || true)"
    rm -f "$tmp_log"
    backup_path="${backup_line#*Backup created and verified: }"
    backup_path="${backup_path%$'\r'}"
    if [[ -n "$backup_path" && -s "$backup_path" ]]; then
        LAST_DEPLOY_BACKUP="$backup_path"
        printf '%s\n' "$backup_path" > "$LAST_BACKUP_FILE"
        log_info "Verified pre-deploy backup recorded: $LAST_DEPLOY_BACKUP"
        return 0
    fi
    log_info "Backup script exited 0 but did not report a non-empty verified archive path."
    return 1
}

run_migration_plan() {
    local slot="$1"
    local out rc=0
    set +e
    out="$(run_helper_in_slot "$slot" python -m app.cli migration-plan 2>&1)"
    rc=$?
    set -e
    PLAN_RAW_OUTPUT="$out"
    PLAN_EXIT_CODE="$rc"
    PLAN_STATUS="$(printf '%s\n' "$out" | awk -F= '$1=="status"{print $2; exit}')"
    PLAN_COMPATIBLE="$(printf '%s\n' "$out" | awk -F= '$1=="compatible"{print $2; exit}')"
    PLAN_CURRENT_REVS="$(printf '%s\n' "$out" | awk -F= '$1=="current_revisions"{print $2; exit}')"
    PLAN_EXPECTED_HEADS="$(printf '%s\n' "$out" | awk -F= '$1=="expected_heads"{print $2; exit}')"
    PLAN_PENDING_COUNT="$(printf '%s\n' "$out" | awk -F= '$1=="pending_count"{print $2; exit}')"
    PLAN_PENDING_REVS="$(printf '%s\n' "$out" | awk -F= '$1=="pending_revisions"{print $2; exit}')"
    PLAN_HAS_DESTRUCTIVE="$(printf '%s\n' "$out" | awk -F= '$1=="has_destructive"{print $2; exit}')"
    PLAN_DESTRUCTIVE_REVS="$(printf '%s\n' "$out" | awk -F= '$1=="destructive_revisions"{print $2; exit}')"
    PLAN_PENDING_COUNT="${PLAN_PENDING_COUNT:-0}"
    return "$rc"
}

check_rollback_image_schema_compat() {
    local slot="$1"
    run_helper_in_slot "$slot" python -c "
import sys
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import text
from app.core.database import ensure_current_engine

cfg = Config('alembic.ini')
expected = sorted(str(r) for r in ScriptDirectory.from_config(cfg).get_heads())
eng = ensure_current_engine()
with eng.connect() as conn:
    rows = conn.execute(text('SELECT version_num FROM alembic_version')).fetchall()
current = sorted(str(r[0]).strip() for r in rows if r and r[0])
print(f'rollback_check current={\",\".join(current) or \"none\"} expected={\",\".join(expected) or \"none\"}')
if not current or set(current) != set(expected):
    sys.exit(1)
"
}

cmd_update() {
    local skip_backup=0
    local no_pull=0
    while [[ $# -gt 0 ]]; do
        case "$1" in
            --skip-backup)
                skip_backup=1
                shift
                ;;
            --no-pull)
                no_pull=1
                shift
                ;;
            -h|--help)
                cat <<'EOF'
Usage: manage.sh update [--skip-backup] [--no-pull]

Safe Blue/Green deployment with single-execution migrations:
  1. Acquire exclusive deploy lock and verify clean Git tree / no incomplete markers
  2. Pull latest code (unless --no-pull) and build updated web image while old slot serves traffic
  3. Inspect pending Alembic migrations (`migration-plan`)
  4. If migrations are pending (short maintenance window):
     - Require backup (refuse --skip-backup)
     - Stop all running web slots before backup and migration
     - Create & verify pre-migration backup via scripts/backup.sh --no-telegram
     - Acquire Compose lock, record migration marker, run `alembic upgrade head` ONCE
     - Start target slot, verify consecutive /health/ready checks, switch Nginx
     - On migration or startup failure against migrated schema, never restart old slot or downgrade DB
  5. If schema is already compatible (0 pending migrations):
     - Optional backup, start target slot, verify /health/ready, switch Nginx, stop old slot
EOF
                return 0
                ;;
            *)
                fail "Unknown option for update: $1"
                ;;
        esac
    done

    require_prereqs
    command -v nginx >/dev/null || fail "Nginx must be available before updating."
    acquire_deploy_lock
    check_restore_not_running

    local CURRENT_SLOT TARGET_SLOT OLD_SLOT TARGET_SVC TARGET_PORT PREV_IMG
    CURRENT_SLOT="$(detect_active_slot)"
    if [[ "$CURRENT_SLOT" == "blue" ]]; then
        TARGET_SLOT="green"
        OLD_SLOT="blue"
    elif [[ "$CURRENT_SLOT" == "green" ]]; then
        TARGET_SLOT="blue"
        OLD_SLOT="green"
    else
        TARGET_SLOT="blue"
        OLD_SLOT="$CURRENT_SLOT"
    fi

    TARGET_SVC="$(slot_service "$TARGET_SLOT")"
    TARGET_PORT="$(slot_port "$TARGET_SLOT")"
    log_step "Deployment plan: current='${CURRENT_SLOT:-none}' -> target='$TARGET_SLOT' (127.0.0.1:$TARGET_PORT)"

    if [[ "$no_pull" -eq 0 ]] && command -v git >/dev/null 2>&1 && git -C "$PROJECT_ROOT" rev-parse --is-inside-work-tree >/dev/null 2>&1; then
        log_step "Checking Git working tree"
        if [[ -n "$(git -C "$PROJECT_ROOT" status --porcelain)" ]]; then
            git -C "$PROJECT_ROOT" status --short >&2
            fail "Uncommitted local changes detected. Commit or stash them before updating."
        fi
        log_info "Working tree is clean."
    fi

    assert_no_incomplete_markers "$TARGET_SLOT"

    if [[ "$no_pull" -eq 0 ]] && command -v git >/dev/null 2>&1 && git -C "$PROJECT_ROOT" rev-parse --is-inside-work-tree >/dev/null 2>&1; then
        log_step "Pulling latest code (git pull --ff-only)"
        git -C "$PROJECT_ROOT" pull --ff-only
    fi

    PREV_IMG="$(save_current_image_id)"

    log_step "Building web Docker image ($WEB_IMAGE)"
    compose --profile blue build web_blue

    wait_for_db

    log_step "Inspecting schema compatibility and pending migrations"
    if ! run_migration_plan "$TARGET_SLOT"; then
        printf '%s\n' "$PLAN_RAW_OUTPUT" >&2
        restore_image_tag "$PREV_IMG"
        fail "Database schema check failed (status=${PLAN_STATUS:-error}, exit=${PLAN_EXIT_CODE}). Live traffic remains on '${OLD_SLOT:-none}'."
    fi
    log_info "Schema plan: status=$PLAN_STATUS, current=$PLAN_CURRENT_REVS, expected=$PLAN_EXPECTED_HEADS, pending=$PLAN_PENDING_COUNT, destructive=$PLAN_HAS_DESTRUCTIVE"

    if [[ "$PLAN_PENDING_COUNT" -gt 0 ]]; then
        if [[ "$skip_backup" -eq 1 ]]; then
            restore_image_tag "$PREV_IMG"
            fail "Refusing --skip-backup: $PLAN_PENDING_COUNT pending migration(s) detected (destructive=$PLAN_HAS_DESTRUCTIVE). A verified backup is required before schema migrations."
        fi

        log_step "Entering short maintenance window: stopping all running web slots before backup and migration"
        stop_all_web_slots

        log_step "Creating verified pre-migration backup"
        if ! run_pre_deploy_backup; then
            restore_image_tag "$PREV_IMG"
            if [[ -n "$OLD_SLOT" ]]; then
                log_step "Pre-migration backup failed; restoring previous slot '$OLD_SLOT'"
                compose --profile "$OLD_SLOT" up -d --no-deps --no-build "$(slot_service "$OLD_SLOT")" || true
                wait_for_slot_health "$OLD_SLOT" "$HEALTH_WAIT_SECONDS" 1 || true
            fi
            fail "Pre-migration backup failed; database was not modified."
        fi

        acquire_compose_lock
        set_deploy_migration_marker "$TARGET_SLOT" "from=${PLAN_CURRENT_REVS} to=${PLAN_EXPECTED_HEADS} backup=${LAST_DEPLOY_BACKUP}"

        log_step "Executing database migrations ONCE (alembic upgrade head) on slot '$TARGET_SLOT'"
        if ! run_helper_in_slot "$TARGET_SLOT" alembic upgrade head; then
            local pre_revs="$PLAN_CURRENT_REVS"
            local post_revs=""
            if run_migration_plan "$TARGET_SLOT"; then
                post_revs="$PLAN_CURRENT_REVS"
            else
                post_revs="$PLAN_CURRENT_REVS"
            fi

            if [[ -n "$post_revs" && "$post_revs" == "$pre_revs" ]]; then
                log_step "Migration failed cleanly with database unchanged at '$post_revs'; restoring previous slot '${OLD_SLOT:-none}'"
                clear_deploy_migration_marker "$TARGET_SLOT"
                restore_image_tag "$PREV_IMG"
                if [[ -n "$OLD_SLOT" ]]; then
                    compose --profile "$OLD_SLOT" up -d --no-deps --no-build "$(slot_service "$OLD_SLOT")" || true
                    wait_for_slot_health "$OLD_SLOT" "$HEALTH_WAIT_SECONDS" 1 || true
                fi
                fail "Database migration failed cleanly; database remained at '$post_revs'. Previous slot '${OLD_SLOT:-none}' restored. Backup: $LAST_DEPLOY_BACKUP"
            else
                fail "Database migration failed in a potentially partial state (before=${pre_revs}, after=${post_revs:-unknown}). All web slots remain stopped and .deploy-migration-in-progress is preserved to protect data. Pre-migration backup: $LAST_DEPLOY_BACKUP. Restore via scripts/restore.sh or resolve migration before starting web."
            fi
        fi

        clear_deploy_migration_marker "$TARGET_SLOT"
        run_helper_in_slot "$TARGET_SLOT" python -m app.cli check-schema || fail "Post-migration schema verification failed."

        log_step "Starting migrated target container '$TARGET_SVC' (127.0.0.1:$TARGET_PORT)"
        compose --profile "$TARGET_SLOT" up -d --no-deps --no-build "$TARGET_SVC"

        if ! wait_for_slot_health "$TARGET_SLOT" "$HEALTH_WAIT_SECONDS" 0; then
            log_step "Target slot '$TARGET_SLOT' failed /health/ready after schema migration; stopping unhealthy container"
            stop_and_remove_slot "$TARGET_SLOT"
            fail "Aborted update: $TARGET_SVC failed /health/ready after migrating schema (${PLAN_CURRENT_REVS} -> ${PLAN_EXPECTED_HEADS}). Traffic was NOT switched, and old slot '${OLD_SLOT:-none}' was NOT restarted against the migrated schema. Fix and re-deploy, or restore backup ($LAST_DEPLOY_BACKUP) before rolling back."
        fi
    else
        if [[ "$skip_backup" -eq 0 ]]; then
            log_step "Creating verified pre-update backup"
            if ! run_pre_deploy_backup; then
                restore_image_tag "$PREV_IMG"
                fail "Pre-update backup failed; live traffic remains untouched on '${OLD_SLOT:-none}'."
            fi
        else
            log_step "Skipping pre-update backup (--skip-backup, 0 pending migrations)"
        fi

        acquire_compose_lock

        log_step "Starting standby container '$TARGET_SVC' (127.0.0.1:$TARGET_PORT)"
        compose --profile "$TARGET_SLOT" up -d --no-deps --no-build "$TARGET_SVC"

        if ! wait_for_slot_health "$TARGET_SLOT" "$HEALTH_WAIT_SECONDS" 0; then
            log_step "Standby slot '$TARGET_SLOT' failed /health/ready; cleaning up and preserving '${OLD_SLOT:-none}'"
            stop_and_remove_slot "$TARGET_SLOT"
            restore_image_tag "$PREV_IMG"
            fail "Aborted update: $TARGET_SVC failed /health/ready within ${HEALTH_WAIT_SECONDS}s. Live traffic remains on '${OLD_SLOT:-none}'."
        fi
    fi

    log_step "Switching Nginx upstream to '$TARGET_SLOT' (127.0.0.1:$TARGET_PORT)"
    switch_nginx_upstream "$TARGET_PORT"
    record_active_slot "$TARGET_SLOT"

    if [[ -n "$OLD_SLOT" && "$OLD_SLOT" != "$TARGET_SLOT" ]]; then
        log_step "Stopping and removing old slot '$OLD_SLOT' container immediately to free DB pool"
        stop_and_remove_slot "$OLD_SLOT"
        log_info "Old slot '$OLD_SLOT' stopped and removed."
    fi

    log_step "Deployment complete -> active slot: $TARGET_SLOT (port $TARGET_PORT)"
}

cmd_rollback() {
    require_prereqs
    acquire_deploy_lock
    acquire_compose_lock

    local CURRENT_SLOT TARGET_SLOT TARGET_SVC TARGET_PORT CUR_IMG PREV_IMG=""
    CURRENT_SLOT="$(detect_active_slot)"
    if [[ "$CURRENT_SLOT" == "blue" ]]; then
        TARGET_SLOT="green"
    elif [[ "$CURRENT_SLOT" == "green" ]]; then
        TARGET_SLOT="blue"
    else
        local saved_slot
        saved_slot="$(read_saved_or_default_slot)"
        if [[ "$saved_slot" == "blue" ]]; then
            TARGET_SLOT="green"
        else
            TARGET_SLOT="blue"
        fi
        log_info "No active blue/green slot running; attempting guarded rollback to slot '$TARGET_SLOT'."
    fi

    TARGET_SVC="$(slot_service "$TARGET_SLOT")"
    TARGET_PORT="$(slot_port "$TARGET_SLOT")"

    assert_no_incomplete_markers "$TARGET_SLOT"

    CUR_IMG="$(get_current_image_id)"

    if ! is_slot_running "$TARGET_SLOT"; then
        [[ -f "$PREVIOUS_IMAGE_FILE" ]] || fail "Standby slot '$TARGET_SLOT' is not running and no previous image ID was recorded in $PREVIOUS_IMAGE_FILE."
        PREV_IMG="$(tr -d '[:space:]' < "$PREVIOUS_IMAGE_FILE" || true)"
        [[ -n "$PREV_IMG" ]] || fail "Previous image record is empty: $PREVIOUS_IMAGE_FILE"
        docker image inspect "$PREV_IMG" >/dev/null 2>&1 || fail "Previous image ($PREV_IMG) is no longer present locally."

        log_step "Staging previous image ($PREV_IMG) as $WEB_IMAGE for schema compatibility check"
        docker tag "$PREV_IMG" "$WEB_IMAGE"
    else
        log_step "Standby slot '$TARGET_SLOT' is already running on port $TARGET_PORT"
    fi

    log_step "Checking schema compatibility of rollback slot '$TARGET_SLOT' before routing traffic"
    if ! check_rollback_image_schema_compat "$TARGET_SLOT"; then
        restore_image_tag "$CUR_IMG"
        local backup_hint=""
        if [[ -f "$LAST_BACKUP_FILE" ]]; then
            backup_hint=" Last recorded pre-deploy backup: $(tr -d '[:space:]' < "$LAST_BACKUP_FILE" || true)."
        fi
        fail "Refusing rollback: database schema is incompatible with rollback target '$TARGET_SLOT'. Destructive database downgrades are never performed automatically.${backup_hint} Restore a compatible backup explicitly with scripts/restore.sh before rolling back. Live slot '${CURRENT_SLOT:-none}' was left untouched."
    fi

    if ! is_slot_running "$TARGET_SLOT"; then
        log_step "Starting rollback slot '$TARGET_SVC' on port $TARGET_PORT"
        compose --profile "$TARGET_SLOT" up -d --no-deps --no-build "$TARGET_SVC"
    fi

    if ! wait_for_slot_health "$TARGET_SLOT" "$HEALTH_WAIT_SECONDS" 1; then
        stop_and_remove_slot "$TARGET_SLOT"
        restore_image_tag "$CUR_IMG"
        fail "Rollback slot '$TARGET_SLOT' failed readiness verification; keeping '${CURRENT_SLOT:-none}' active."
    fi

    log_step "Switching Nginx upstream back to '$TARGET_SLOT' (127.0.0.1:$TARGET_PORT)"
    switch_nginx_upstream "$TARGET_PORT"
    record_active_slot "$TARGET_SLOT"

    if [[ -n "$CURRENT_SLOT" && "$CURRENT_SLOT" != "$TARGET_SLOT" ]]; then
        log_step "Stopping and removing previous slot '$CURRENT_SLOT' immediately to free DB pool"
        stop_and_remove_slot "$CURRENT_SLOT"
    fi

    if [[ -n "$CUR_IMG" && "$CUR_IMG" != "$PREV_IMG" ]]; then
        printf '%s\n' "$CUR_IMG" > "$PREVIOUS_IMAGE_FILE"
    fi

    log_step "Rollback complete -> active slot: $TARGET_SLOT (port $TARGET_PORT)"
}

cmd_start() {
    require_prereqs
    acquire_deploy_lock
    check_restore_not_running
    local slot svc port
    slot="$(read_saved_or_default_slot)"
    svc="$(slot_service "$slot")"
    port="$(slot_port "$slot")"

    assert_no_incomplete_markers "$slot"

    log_step "Starting Valhalla Tutor on slot '$slot' (127.0.0.1:$port)"
    if active_db_is_external; then
        log_info "Active database is external; starting '$svc' without local 'db'."
        compose --profile "$slot" up -d --no-deps "$svc"
    else
        if has_local_db_profile; then
            COMPOSE_PROFILES=local-db compose up -d db
        fi
        compose --profile "$slot" up -d --no-deps "$svc"
    fi

    wait_for_slot_health "$slot" "$HEALTH_WAIT_SECONDS" 0 || fail "Slot '$slot' failed /health/ready check."
    switch_nginx_upstream "$port"
    record_active_slot "$slot"

    local other_slot="green"
    if [[ "$slot" == "green" ]]; then
        other_slot="blue"
    fi
    if is_slot_running "$other_slot"; then
        log_step "Stopping inactive slot '$other_slot' container to stay within DB pool limits"
        stop_and_remove_slot "$other_slot"
    fi
}

cmd_stop() {
    require_prereqs
    acquire_deploy_lock
    log_step "Stopping running Valhalla Tutor containers (preserving volumes and data)"
    compose --profile blue stop web_blue >/dev/null 2>&1 || true
    compose --profile green stop web_green >/dev/null 2>&1 || true
    compose --profile legacy stop web >/dev/null 2>&1 || true
    COMPOSE_PROFILES=local-db compose stop db >/dev/null 2>&1 || true
    log_info "Containers stopped."
}

cmd_restart() {
    require_prereqs
    acquire_deploy_lock
    check_restore_not_running
    local slot svc
    slot="$(read_saved_or_default_slot)"
    svc="$(slot_service "$slot")"

    assert_no_incomplete_markers "$slot"

    log_step "Restarting active slot '$slot' ($svc)"
    if ! active_db_is_external && has_local_db_profile; then
        COMPOSE_PROFILES=local-db compose up -d db
    fi
    compose --profile "$slot" up -d --no-deps "$svc"
    compose --profile "$slot" restart "$svc"
    wait_for_slot_health "$slot" "$HEALTH_WAIT_SECONDS" 0 || fail "Slot '$slot' failed /health/ready after restart."
}

cmd_status() {
    require_prereqs

    local active_slot svc container port health_url
    active_slot="$(detect_active_slot)"

    log_step "Blue/Green deployment status"
    if [[ -n "$active_slot" ]]; then
        svc="$(slot_service "$active_slot")"
        container="$(slot_container "$active_slot")"
        port="$(slot_port "$active_slot")"
        local inspect_info
        inspect_info="$(docker inspect -f 'status={{.State.Status}}, health={{if .State.Health}}{{.State.Health.Status}}{{else}}n/a{{end}}, started={{.State.StartedAt}}' "$container" 2>/dev/null || printf 'unavailable')"
        log_info "Active slot: $active_slot (service=$svc, port=127.0.0.1:$port)"
        log_info "Container  : $container ($inspect_info)"
    else
        log_info "Active slot: NONE RUNNING (saved preference: $(read_saved_or_default_slot))"
    fi

    log_step "Nginx upstream ($NGINX_UPSTREAM_FILE)"
    if [[ -r "$NGINX_UPSTREAM_FILE" ]]; then
        grep -E 'server ' "$NGINX_UPSTREAM_FILE" | sed 's/^[[:space:]]*/    /' || true
    elif command -v sudo >/dev/null 2>&1 && sudo test -r "$NGINX_UPSTREAM_FILE" 2>/dev/null; then
        sudo grep -E 'server ' "$NGINX_UPSTREAM_FILE" | sed 's/^[[:space:]]*/    /' || true
    else
        log_info "Upstream snippet not present or not readable: $NGINX_UPSTREAM_FILE"
    fi

    log_step "Container overview"
    compose --profile blue --profile green --profile legacy ps -a

    log_step "Git commit"
    if command -v git >/dev/null 2>&1 && git -C "$PROJECT_ROOT" rev-parse --is-inside-work-tree >/dev/null 2>&1; then
        local branch commit dirty_state
        branch="$(git -C "$PROJECT_ROOT" rev-parse --abbrev-ref HEAD 2>/dev/null || printf 'unknown')"
        commit="$(git -C "$PROJECT_ROOT" rev-parse --short HEAD 2>/dev/null || printf 'unknown')"
        if [[ -n "$(git -C "$PROJECT_ROOT" status --porcelain)" ]]; then
            dirty_state="dirty"
        else
            dirty_state="clean"
        fi
        log_info "$branch @ $commit ($dirty_state)"
    else
        log_info "Git metadata unavailable"
    fi

    log_step "Active database & Alembic revision"
    if [[ -n "$active_slot" ]]; then
        svc="$(slot_service "$active_slot")"
        compose --profile "$active_slot" exec -T "$svc" python -m app.cli show-db-config || log_info "Could not read active database config."
        compose --profile "$active_slot" exec -T "$svc" alembic current || log_info "Could not read Alembic revision."
        if active_db_is_external && COMPOSE_PROFILES=local-db compose ps --status running --services 2>/dev/null | grep -qx "db"; then
            log_info "Notice: Unused local 'db' container is still running. Run './scripts/manage.sh detach-local-db' to stop/remove it cleanly."
        fi
    else
        log_info "No active web slot container is running."
    fi

    if [[ -n "$active_slot" ]]; then
        port="$(slot_port "$active_slot")"
        health_url="http://127.0.0.1:${port}/health/ready"
        log_step "Readiness endpoint ($health_url)"
        if command -v curl >/dev/null 2>&1; then
            local resp
            if resp="$(curl -fsS "$health_url" 2>/dev/null)"; then
                log_info "READY: $resp"
            else
                log_info "NOT READY or unreachable"
                return 1
            fi
        elif compose --profile "$active_slot" exec -T "$(slot_service "$active_slot")" curl -fsS "http://localhost:8000/health/ready" >/dev/null 2>&1; then
            log_info "READY"
        else
            log_info "NOT READY or unreachable"
            return 1
        fi
    fi
}

_set_env_compose_profiles() {
    local profile_val="$1"
    if [[ ! -f "$ENV_FILE" ]]; then
        return 0
    fi
    local ts backup_env tmp_env
    ts="$(date -u '+%Y%m%dT%H%M%SZ')"
    backup_env="${ENV_FILE}.bak.${ts}"
    cp "$ENV_FILE" "$backup_env"
    chmod 600 "$backup_env" 2>/dev/null || true

    tmp_env="$(mktemp "${ENV_FILE}.tmp.XXXXXX")"
    if grep -qE '^COMPOSE_PROFILES=' "$ENV_FILE"; then
        sed "s/^COMPOSE_PROFILES=.*/COMPOSE_PROFILES=${profile_val}/" "$ENV_FILE" > "$tmp_env"
    else
        cp "$ENV_FILE" "$tmp_env"
        printf '\nCOMPOSE_PROFILES=%s\n' "$profile_val" >> "$tmp_env"
    fi
    chmod 600 "$tmp_env" 2>/dev/null || true
    mv "$tmp_env" "$ENV_FILE"
    log_info "Updated $ENV_FILE (COMPOSE_PROFILES=${profile_val}). Backup saved at $backup_env"
}

_start_local_db_container_and_enable_profile() {
    log_step "Enabling local-db profile in .env and starting local PostgreSQL (valhalla_db)"
    _set_env_compose_profiles "local-db"
    COMPOSE_PROFILES=local-db compose up -d db

    local pg_user pg_db
    pg_user="$(read_env_var "POSTGRES_USER" "postgres")"
    pg_db="$(read_env_var "POSTGRES_DB" "valhalla_db")"

    local ready=0
    for _ in $(seq 1 30); do
        if COMPOSE_PROFILES=local-db compose exec -T db pg_isready -U "$pg_user" -d "$pg_db" >/dev/null 2>&1; then
            ready=1
            break
        fi
        sleep 2
    done
    [[ "$ready" -eq 1 ]] || fail "Local PostgreSQL container did not become ready within 60 seconds."
    log_info "Local PostgreSQL container (valhalla_db) is running and ready."
}

cmd_start_local_db() {
    require_prereqs
    _start_local_db_container_and_enable_profile
}

cmd_rollback_local() {
    require_prereqs
    acquire_deploy_lock

    log_step "Checking active external database"
    if ! active_db_is_external; then
        fail "Active database is already local."
    fi

    _start_local_db_container_and_enable_profile

    log_step "Dumping current external database, restoring into local db, and switching app to local"
    run_web_py -m app.cli rollback-local

    local slot svc
    slot="$(read_saved_or_default_slot)"
    svc="$(slot_service "$slot")"
    log_step "Ensuring slot '$slot' ($svc) runs cleanly on local database"
    compose --profile "$slot" up -d --no-deps "$svc"
    wait_for_slot_health "$slot" "$HEALTH_WAIT_SECONDS" 0 || fail "Slot '$slot' failed /health/ready check."
    log_step "Rollback to local PostgreSQL complete"
}

cmd_detach_local_db() {
    require_prereqs
    acquire_deploy_lock

    log_step "Verifying active database is healthy and external"
    if ! active_db_is_external; then
        fail "Active database is currently local. Migrate to an external PostgreSQL database in Settings first."
    fi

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
print(f'Verified external DB: {info.host}:{info.port}/{info.dbname} (source={info.source}, sslmode={info.sslmode})')
" || fail "Active external database is not reachable; keeping local 'db' container untouched."

    log_step "Stopping and removing unused local PostgreSQL container (valhalla_db)"
    COMPOSE_PROFILES=local-db compose stop db >/dev/null 2>&1 || true
    COMPOSE_PROFILES=local-db compose rm -f db >/dev/null 2>&1 || true
    log_info "Local 'db' container stopped/removed (postgres_data volume preserved as fallback)."

    log_step "Disabling local-db profile in .env"
    _set_env_compose_profiles ""

    local slot svc
    slot="$(read_saved_or_default_slot)"
    svc="$(slot_service "$slot")"
    log_step "Ensuring slot '$slot' ($svc) runs cleanly without local db"
    compose --profile "$slot" up -d --no-deps "$svc"
    wait_for_slot_health "$slot" "$HEALTH_WAIT_SECONDS" 0 || fail "Slot '$slot' failed /health/ready check."
    log_info "Local database container detached cleanly."
}

cmd_logs() {
    require_prereqs
    local slot svc
    slot="$(read_saved_or_default_slot)"
    svc="$(slot_service "$slot")"
    log_step "Streaming logs for slot '$slot' ($svc) (Ctrl+C to exit)"
    compose --profile "$slot" logs -f --tail=100 "$svc" "$@"
}

usage() {
    cat <<'EOF'
Usage: scripts/manage.sh <command> [options]

Manage the Valhalla Tutor Blue/Green Docker Compose stack on a single VPS.

Commands:
  update [--skip-backup] [--no-pull]  Safe locked deploy (maintenance window + backup + single migration when pending, readiness check, Nginx switch)
  rollback                            Switch Nginx upstream and active container back to the previous compatible image/slot
  start                               Start the active slot (default: blue) and verify /health/ready
  stop                                Gracefully stop running containers without deleting volumes or data
  restart                             Restart the active slot and verify /health/ready
  status                              Show active Blue/Green slot, Nginx upstream target, Git commit, DB/Alembic, and /health/ready
  detach-local-db                     Stop/remove idle local 'db' container and disable COMPOSE_PROFILES=local-db after migrating to external DB
  start-local-db                      Enable COMPOSE_PROFILES=local-db and start the local PostgreSQL container (valhalla_db)
  rollback-local                      Start local 'db', dump external DB, restore into local 'db', and switch back to local DB
  init-vps-approval [--write-env]     Generate host-only Ed25519 keypair for independent VPS staff approval
  vps-approvals [--status STATUS]     List pending (or filtered) VPS staff approval requests
  vps-approve <REQUEST_CODE>          Review, explicitly confirm, sign on host, and execute/reject a VPS approval request
  logs                                Stream recent logs from the active web slot
  help                                Show this help message
EOF
}

main() {
    if [[ $# -eq 0 ]]; then
        usage
        exit 1
    fi

    local cmd="$1"
    shift

    case "$cmd" in
        update)
            cmd_update "$@"
            ;;
        rollback)
            cmd_rollback "$@"
            ;;
        start)
            cmd_start "$@"
            ;;
        stop)
            cmd_stop "$@"
            ;;
        restart)
            cmd_restart "$@"
            ;;
        status)
            cmd_status "$@"
            ;;
        detach-local-db)
            cmd_detach_local_db "$@"
            ;;
        start-local-db)
            cmd_start_local_db "$@"
            ;;
        rollback-local)
            cmd_rollback_local "$@"
            ;;
        init-vps-approval)
            python3 "$SCRIPT_DIR/vps_approve.py" --compose-file "$COMPOSE_FILE" init-key "$@"
            ;;
        vps-approvals)
            python3 "$SCRIPT_DIR/vps_approve.py" --compose-file "$COMPOSE_FILE" list "$@"
            ;;
        vps-approve)
            python3 "$SCRIPT_DIR/vps_approve.py" --compose-file "$COMPOSE_FILE" review "$@"
            ;;
        logs)
            cmd_logs "$@"
            ;;
        -h|--help|help)
            usage
            ;;
        *)
            printf 'Error: Unknown command "%s"\n\n' "$cmd" >&2
            usage >&2
            exit 1
            ;;
    esac
}

# setup.sh sources the same deployment locks, health checks and upstream switch.
if [[ "${BASH_SOURCE[0]}" == "$0" ]]; then
    main "$@"
fi
