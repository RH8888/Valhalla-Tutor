#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
COMPOSE_FILE="${COMPOSE_FILE:-$PROJECT_ROOT/docker-compose.yml}"
ENV_FILE="${ENV_FILE:-$PROJECT_ROOT/.env}"

NGINX_UPSTREAM_FILE="${NGINX_UPSTREAM_FILE:-/etc/nginx/snippets/valhalla-upstream.conf}"
ACTIVE_SLOT_FILE="${ACTIVE_SLOT_FILE:-$PROJECT_ROOT/.active_slot}"
PREVIOUS_IMAGE_FILE="${PREVIOUS_IMAGE_FILE:-$PROJECT_ROOT/.previous_web_image}"
WEB_IMAGE="${WEB_IMAGE:-valhalla-tutor-web:latest}"
DRAIN_SECONDS="${DRAIN_SECONDS:-5}"
HEALTH_WAIT_SECONDS="${HEALTH_WAIT_SECONDS:-35}"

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
    docker compose --project-directory "$PROJECT_ROOT" -f "$COMPOSE_FILE" "$@"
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

run_web_py() {
    local active_slot svc
    active_slot="$(detect_active_slot)"
    if [[ -n "$active_slot" ]]; then
        svc="$(slot_service "$active_slot")"
        compose --profile "$active_slot" exec -T "$svc" python "$@"
    else
        compose --profile blue run --rm -T --no-deps --entrypoint "" web_blue python "$@"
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
    [[ -f "$COMPOSE_FILE" ]] || fail "Compose file not found: $COMPOSE_FILE"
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

wait_for_slot_health() {
    local slot="$1"
    local max_wait="${2:-$HEALTH_WAIT_SECONDS}"
    local svc port url
    svc="$(slot_service "$slot")"
    port="$(slot_port "$slot")"
    url="http://127.0.0.1:${port}/health/db"

    log_step "Verifying health of slot '$slot' ($url, timeout ${max_wait}s)"
    for _ in $(seq 1 "$max_wait"); do
        if command -v curl >/dev/null 2>&1; then
            if curl -fsS "$url" >/dev/null 2>&1; then
                log_info "Slot '$slot' is healthy on port $port."
                return 0
            fi
        elif compose --profile "$slot" exec -T "$svc" curl -fsS "http://localhost:8000/health/db" >/dev/null 2>&1; then
            log_info "Slot '$slot' is healthy inside container."
            return 0
        fi
        sleep 1
    done

    printf '\nRecent %s logs (last 30 lines):\n' "$svc" >&2
    compose --profile "$slot" logs --tail=30 "$svc" >&2 || true
    return 1
}

stop_and_remove_slot() {
    local slot="$1"
    local svc
    svc="$(slot_service "$slot")"
    compose --profile "$slot" stop "$svc" >/dev/null 2>&1 || true
    compose --profile "$slot" rm -f "$svc" >/dev/null 2>&1 || true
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
        log_info "nginx binary not found in PATH; skipping upstream switch for port $target_port."
        rm -f "$tmp_file" "$backup_file"
        return 0
    fi

    run_privileged mkdir -p "$upstream_dir"
    if run_privileged test -f "$NGINX_UPSTREAM_FILE"; then
        had_existing=1
        run_privileged cp "$NGINX_UPSTREAM_FILE" "$backup_file"
    fi

    run_privileged mv "$tmp_file" "$NGINX_UPSTREAM_FILE"

    if ! run_privileged nginx -t >/dev/null 2>&1; then
        if [[ "$had_existing" -eq 1 ]]; then
            run_privileged mv "$backup_file" "$NGINX_UPSTREAM_FILE" || true
        else
            run_privileged rm -f "$NGINX_UPSTREAM_FILE" || true
        fi
        fail "nginx configuration test failed after updating $NGINX_UPSTREAM_FILE; reverted upstream change."
    fi

    rm -f "$backup_file"
    if command -v systemctl >/dev/null 2>&1; then
        run_privileged systemctl reload nginx
    else
        run_privileged nginx -s reload
    fi
    log_info "Nginx upstream switched to 127.0.0.1:${target_port} and reloaded cleanly."
}

record_active_slot() {
    printf '%s\n' "$1" > "$ACTIVE_SLOT_FILE"
}

save_current_image_id() {
    if docker image inspect "$WEB_IMAGE" >/dev/null 2>&1; then
        docker image inspect -f '{{.Id}}' "$WEB_IMAGE" > "$PREVIOUS_IMAGE_FILE" 2>/dev/null || true
    fi
}

cmd_update() {
    local skip_backup=0
    while [[ $# -gt 0 ]]; do
        case "$1" in
            --skip-backup)
                skip_backup=1
                shift
                ;;
            -h|--help)
                cat <<'EOF'
Usage: manage.sh update [--skip-backup]

Zero-downtime Blue/Green deployment update:
  1. Detect active slot (blue:8001 or green:8002; first migration defaults target to blue)
  2. Check clean Git tree, create local backup via scripts/backup.sh --no-telegram, pull latest code
  3. Build updated web image once and run alembic upgrade head
  4. Start standby slot and poll /health/db (aborting & cleaning up standby on failure)
  5. Atomically update Nginx upstream, reload Nginx, and immediately stop/remove old slot
EOF
                return 0
                ;;
            *)
                fail "Unknown option for update: $1"
                ;;
        esac
    done

    require_prereqs

    local CURRENT_SLOT TARGET_SLOT OLD_SLOT TARGET_SVC TARGET_PORT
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
    log_step "Blue/Green deployment plan: current='${CURRENT_SLOT:-none}' -> target='$TARGET_SLOT' (127.0.0.1:$TARGET_PORT)"

    if command -v git >/dev/null 2>&1 && git -C "$PROJECT_ROOT" rev-parse --is-inside-work-tree >/dev/null 2>&1; then
        log_step "Checking Git working tree"
        if [[ -n "$(git -C "$PROJECT_ROOT" status --porcelain)" ]]; then
            git -C "$PROJECT_ROOT" status --short >&2
            fail "Uncommitted local changes detected. Commit or stash them before updating."
        fi
        log_info "Working tree is clean."
    fi

    if [[ "$skip_backup" -eq 0 ]]; then
        log_step "Creating pre-update local backup"
        [[ -f "$SCRIPT_DIR/backup.sh" ]] || fail "Backup script not found: $SCRIPT_DIR/backup.sh"
        bash "$SCRIPT_DIR/backup.sh" --no-telegram
    else
        log_step "Skipping pre-update backup (--skip-backup)"
    fi

    if command -v git >/dev/null 2>&1 && git -C "$PROJECT_ROOT" rev-parse --is-inside-work-tree >/dev/null 2>&1; then
        log_step "Pulling latest code (git pull --ff-only)"
        git -C "$PROJECT_ROOT" pull --ff-only
    fi

    save_current_image_id

    log_step "Building web Docker image ($WEB_IMAGE)"
    compose --profile blue build web_blue

    wait_for_db

    log_step "Running database migrations (alembic upgrade head) on slot '$TARGET_SLOT'"
    compose --profile "$TARGET_SLOT" run --rm --no-deps "$TARGET_SVC" alembic upgrade head

    log_step "Starting standby container '$TARGET_SVC' (127.0.0.1:$TARGET_PORT)"
    compose --profile "$TARGET_SLOT" up -d --no-deps --no-build "$TARGET_SVC"

    if ! wait_for_slot_health "$TARGET_SLOT" "$HEALTH_WAIT_SECONDS"; then
        log_step "Standby slot '$TARGET_SLOT' failed health check; cleaning up and preserving '${OLD_SLOT:-none}'"
        stop_and_remove_slot "$TARGET_SLOT"
        if [[ -f "$PREVIOUS_IMAGE_FILE" ]]; then
            local prev_img
            prev_img="$(tr -d '[:space:]' < "$PREVIOUS_IMAGE_FILE" || true)"
            if [[ -n "$prev_img" ]] && docker image inspect "$prev_img" >/dev/null 2>&1; then
                docker tag "$prev_img" "$WEB_IMAGE" >/dev/null 2>&1 || true
            fi
        fi
        fail "Aborted update: $TARGET_SVC failed /health/db within ${HEALTH_WAIT_SECONDS}s. Live traffic remains on '${OLD_SLOT:-none}'."
    fi

    log_step "Switching Nginx upstream to '$TARGET_SLOT' (127.0.0.1:$TARGET_PORT)"
    switch_nginx_upstream "$TARGET_PORT"
    record_active_slot "$TARGET_SLOT"

    if [[ -n "$OLD_SLOT" && "$OLD_SLOT" != "$TARGET_SLOT" ]]; then
        log_step "Stopping and removing old slot '$OLD_SLOT' container immediately to free DB pool"
        stop_and_remove_slot "$OLD_SLOT"
        log_info "Old slot '$OLD_SLOT' stopped and removed."
    fi

    log_step "Zero-downtime update complete -> active slot: $TARGET_SLOT (port $TARGET_PORT)"
}

cmd_rollback() {
    require_prereqs

    local CURRENT_SLOT TARGET_SLOT TARGET_SVC TARGET_PORT
    CURRENT_SLOT="$(detect_active_slot)"
    if [[ "$CURRENT_SLOT" == "blue" ]]; then
        TARGET_SLOT="green"
    elif [[ "$CURRENT_SLOT" == "green" ]]; then
        TARGET_SLOT="blue"
    else
        fail "No active blue or green slot is currently running."
    fi

    TARGET_SVC="$(slot_service "$TARGET_SLOT")"
    TARGET_PORT="$(slot_port "$TARGET_SLOT")"

    if ! is_slot_running "$TARGET_SLOT"; then
        [[ -f "$PREVIOUS_IMAGE_FILE" ]] || fail "Standby slot '$TARGET_SLOT' is not running and no previous image ID was recorded in $PREVIOUS_IMAGE_FILE."
        local prev_img
        prev_img="$(tr -d '[:space:]' < "$PREVIOUS_IMAGE_FILE" || true)"
        [[ -n "$prev_img" ]] || fail "Previous image record is empty: $PREVIOUS_IMAGE_FILE"
        docker image inspect "$prev_img" >/dev/null 2>&1 || fail "Previous image ($prev_img) is no longer present locally."

        log_step "Restoring $WEB_IMAGE tag to previous image ($prev_img)"
        docker tag "$prev_img" "$WEB_IMAGE"

        log_step "Starting rollback slot '$TARGET_SVC' on port $TARGET_PORT"
        compose --profile "$TARGET_SLOT" up -d --no-deps --no-build "$TARGET_SVC"
    else
        log_step "Standby slot '$TARGET_SLOT' is already running on port $TARGET_PORT"
    fi

    if ! wait_for_slot_health "$TARGET_SLOT" "$HEALTH_WAIT_SECONDS"; then
        stop_and_remove_slot "$TARGET_SLOT"
        fail "Rollback slot '$TARGET_SLOT' failed health verification; keeping '$CURRENT_SLOT' active."
    fi

    log_step "Switching Nginx upstream back to '$TARGET_SLOT' (127.0.0.1:$TARGET_PORT)"
    switch_nginx_upstream "$TARGET_PORT"
    record_active_slot "$TARGET_SLOT"

    log_step "Stopping and removing previous slot '$CURRENT_SLOT' immediately to free DB pool"
    stop_and_remove_slot "$CURRENT_SLOT"

    log_step "Rollback complete -> active slot: $TARGET_SLOT (port $TARGET_PORT)"
}

cmd_start() {
    require_prereqs
    local slot svc port
    slot="$(read_saved_or_default_slot)"
    svc="$(slot_service "$slot")"
    port="$(slot_port "$slot")"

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

    wait_for_slot_health "$slot" "$HEALTH_WAIT_SECONDS" || fail "Slot '$slot' failed /health/db check."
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
    log_step "Stopping running Valhalla Tutor containers (preserving volumes and data)"
    compose --profile blue stop web_blue >/dev/null 2>&1 || true
    compose --profile green stop web_green >/dev/null 2>&1 || true
    compose --profile legacy stop web >/dev/null 2>&1 || true
    COMPOSE_PROFILES=local-db compose stop db >/dev/null 2>&1 || true
    log_info "Containers stopped."
}

cmd_restart() {
    require_prereqs
    local slot svc
    slot="$(read_saved_or_default_slot)"
    svc="$(slot_service "$slot")"

    log_step "Restarting active slot '$slot' ($svc)"
    if ! active_db_is_external && has_local_db_profile; then
        COMPOSE_PROFILES=local-db compose up -d db
    fi
    compose --profile "$slot" up -d --no-deps "$svc"
    compose --profile "$slot" restart "$svc"
    wait_for_slot_health "$slot" "$HEALTH_WAIT_SECONDS" || fail "Slot '$slot' failed /health/db after restart."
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
        health_url="http://127.0.0.1:${port}/health/db"
        log_step "Health endpoint ($health_url)"
        if command -v curl >/dev/null 2>&1; then
            local resp
            if resp="$(curl -fsS "$health_url" 2>/dev/null)"; then
                log_info "HEALTHY: $resp"
            else
                log_info "UNHEALTHY or unreachable"
                return 1
            fi
        elif compose --profile "$active_slot" exec -T "$(slot_service "$active_slot")" curl -fsS "http://localhost:8000/health/db" >/dev/null 2>&1; then
            log_info "HEALTHY"
        else
            log_info "UNHEALTHY or unreachable"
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
    wait_for_slot_health "$slot" "$HEALTH_WAIT_SECONDS" || fail "Slot '$slot' failed /health/db check."
    log_step "Rollback to local PostgreSQL complete"
}

cmd_detach_local_db() {
    require_prereqs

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
    wait_for_slot_health "$slot" "$HEALTH_WAIT_SECONDS" || fail "Slot '$slot' failed /health/db check."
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
  update [--skip-backup]  Zero-downtime Blue/Green deploy (backup, pull, build, migrate, healthcheck, switch Nginx, drain, stop old slot)
  rollback                Switch Nginx upstream and active container back to the previous image/slot
  start                   Start the active slot (default: blue) and verify /health/db
  stop                    Gracefully stop running containers without deleting volumes or data
  restart                 Restart the active slot and verify /health/db
  status                  Show active Blue/Green slot, Nginx upstream target, Git commit, DB/Alembic, and /health/db
  detach-local-db         Stop/remove idle local 'db' container and disable COMPOSE_PROFILES=local-db after migrating to external DB
  start-local-db          Enable COMPOSE_PROFILES=local-db and start the local PostgreSQL container (valhalla_db)
  rollback-local          Start local 'db', dump external DB, restore into local 'db', and switch back to local DB
  logs                    Stream recent logs from the active web slot
  help                    Show this help message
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

main "$@"
