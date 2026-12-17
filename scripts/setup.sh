#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
COMPOSE_FILE="${COMPOSE_FILE:-$PROJECT_ROOT/docker-compose.yml}"
ENV_FILE="${ENV_FILE:-$PROJECT_ROOT/.env}"

log_step() {
    printf '\n==> %s\n' "$1"
}

log_info() {
    printf '    %s\n' "$1"
}

log_warn() {
    printf '    WARNING: %s\n' "$1" >&2
}

fail() {
    printf '\nERROR: %s\n' "$1" >&2
    exit 1
}

TMP_ENV=""
cleanup_setup() {
    if [[ -n "$TMP_ENV" && -f "$TMP_ENV" ]]; then
        rm -f "$TMP_ENV"
    fi
}
trap cleanup_setup EXIT
trap 'printf "\nERROR: Setup interrupted or failed at line %d.\n" "$LINENO" >&2' ERR

compose() {
    docker compose --project-directory "$PROJECT_ROOT" -f "$COMPOSE_FILE" "$@"
}

url_encode() {
    local raw="$1"
    local encoded=""
    local LC_ALL=C
    local i char hex
    for (( i=0; i<${#raw}; i++ )); do
        char="${raw:i:1}"
        case "$char" in
            [a-zA-Z0-9.~_-])
                encoded+="$char"
                ;;
            *)
                printf -v hex '%%%02X' "'$char"
                encoded+="$hex"
                ;;
        esac
    done
    printf '%s' "$encoded"
}

redact_secret() {
    local text="$1"
    local secret="${2:-}"
    if [[ -n "$secret" ]]; then
        printf '%s' "${text//"$secret"/[REDACTED]}"
    else
        printf '%s' "$text"
    fi
}

gen_hex_secret() {
    openssl rand -hex 32
}

gen_db_password() {
    openssl rand -base64 32 | tr -d '/+=\n' | head -c 32
}

read_existing_env_var() {
    local key="$1"
    if [[ ! -f "$ENV_FILE" ]]; then
        return 1
    fi
    local val
    val="$(grep -E "^${key}=" "$ENV_FILE" | tail -n 1 | cut -d '=' -f 2- || true)"
    val="${val%$'\r'}"
    val="${val#\"}"
    val="${val%\"}"
    val="${val#\'}"
    val="${val%\'}"
    [[ -n "$val" ]] || return 1
    printf '%s' "$val"
}

prompt_default() {
    local prompt_text="$1"
    local default_val="$2"
    local input_val=""
    read -r -p "${prompt_text} [${default_val}]: " input_val
    input_val="${input_val:-$default_val}"
    printf '%s' "$input_val"
}

validate_no_ws_no_dash() {
    local label="$1"
    local value="$2"
    if [[ -z "$value" ]]; then
        log_warn "$label cannot be empty."
        return 1
    fi
    if [[ "$value" == -* ]]; then
        log_warn "$label cannot start with '-'."
        return 1
    fi
    if [[ "$value" =~ [[:space:]] ]]; then
        log_warn "$label cannot contain whitespace."
        return 1
    fi
    return 0
}

check_prereqs() {
    log_step "Checking prerequisites"
    command -v docker >/dev/null 2>&1 || fail "Docker is not installed or not in PATH."
    docker compose version >/dev/null 2>&1 || fail "Docker Compose v2 plugin ('docker compose') is required."
    command -v openssl >/dev/null 2>&1 || fail "openssl is required to generate cryptographic keys."
    [[ -f "$COMPOSE_FILE" ]] || fail "docker-compose.yml not found at $COMPOSE_FILE"
    docker info >/dev/null 2>&1 || fail "Docker daemon is not running or current user lacks Docker socket permissions."
    log_info "Docker, Docker Compose, and OpenSSL are ready."
}

test_external_postgres() {
    local host="$1"
    local port="$2"
    local dbname="$3"
    local user="$4"
    local password="$5"
    local sslmode="$6"

    log_step "Running mandatory pre-flight checks against external PostgreSQL (${host}:${port}/${dbname}, sslmode=${sslmode})"

    local output=""
    local err_file=""
    local status=0
    err_file="$(mktemp)"
    set +e
    output="$(docker run --rm \
        -e PGPASSWORD="$password" \
        -e PGSSLMODE="$sslmode" \
        -e PGCONNECT_TIMEOUT="10" \
        postgres:19-alpine \
        psql \
        -h "$host" \
        -p "$port" \
        -U "$user" \
        -d "$dbname" \
        -v ON_ERROR_STOP=1 \
        -X \
        -q \
        -A \
        -t \
        -c "SHOW server_version_num;" \
        -c "SHOW server_version;" \
        -c "CREATE TEMP TABLE _valhalla_setup_check (id int); DROP TABLE _valhalla_setup_check; SELECT has_schema_privilege(current_user, 'public', 'CREATE');" \
        -c "SELECT COUNT(*) FROM pg_tables WHERE schemaname = 'public';" \
        2>"$err_file")"
    status=$?
    set -e

    if [[ "$status" -ne 0 ]]; then
        local raw_err safe_err
        raw_err="$(cat "$err_file" 2>/dev/null || true)"
        rm -f "$err_file"
        if [[ -z "$raw_err" ]]; then
            raw_err="$output"
        fi
        safe_err="$(redact_secret "$raw_err" "$password")"
        log_warn "Pre-flight check failed (exit code $status):"
        printf '%s\n' "$safe_err" >&2
        return 1
    fi
    rm -f "$err_file"

    mapfile -t LINES <<< "$output"
    local version_num="" version_str="" create_priv="" table_count=""
    local line
    for line in "${LINES[@]}"; do
        line="${line%$'\r'}"
        [[ -z "$line" ]] && continue
        if [[ -z "$version_num" ]]; then
            version_num="$line"
        elif [[ -z "$version_str" ]]; then
            version_str="$line"
        elif [[ -z "$create_priv" ]]; then
            create_priv="$line"
        elif [[ -z "$table_count" ]]; then
            table_count="$line"
        fi
    done

    if [[ ! "$version_num" =~ ^[0-9]+$ ]]; then
        log_warn "Unexpected PostgreSQL version output."
        return 1
    fi

    log_info "Connection & SSL (${sslmode}) verified: PostgreSQL ${version_str}"

    if [[ "$version_num" -lt 150000 || "$version_num" -gt 199999 ]]; then
        log_warn "PostgreSQL 15 through 19 is supported for external servers. Detected version: ${version_str}."
        return 1
    fi

    if [[ "$create_priv" != "t" ]]; then
        log_warn "Database user '$user' lacks CREATE privileges on schema 'public'."
        return 1
    fi
    log_info "DDL & write privileges verified (CREATE TEMP TABLE + schema 'public' CREATE)."

    if [[ ! "$table_count" =~ ^[0-9]+$ ]]; then
        log_warn "Unable to inspect existing tables in schema 'public'."
        return 1
    fi

    EXT_EXISTING_TABLE_COUNT="$table_count"
    if [[ "$table_count" -gt 0 ]]; then
        log_warn "Target schema 'public' already contains ${table_count} table(s)."
        local confirm_existing=""
        read -r -p "    Continue setup against this existing schema instead of an empty database? [y/N]: " confirm_existing
        case "${confirm_existing,,}" in
            y|yes)
                log_info "Proceeding with existing schema (${table_count} tables)."
                ;;
            *)
                log_info "Aborted continuing against non-empty target schema."
                return 2
                ;;
        esac
    else
        log_info "Target schema 'public' is empty (0 tables)."
    fi

    return 0
}

prompt_database_mode() {
    DB_MODE=""
    COMPOSE_PROFILES_VAL="local-db"
    PG_HOST="db"
    PG_PORT="5432"
    PG_USER="postgres"
    PG_PASSWORD=""
    PG_DB="valhalla_db"
    PG_SSLMODE="prefer"
    EXT_EXISTING_TABLE_COUNT=0
    DB_URL_VAL=""

    while true; do
        log_step "Database Mode Selection"
        echo "  1) Local PostgreSQL (Docker container inside this Compose stack)"
        echo "  2) External / Remote PostgreSQL (dedicated server or managed database)"
        local choice=""
        read -r -p "Select database mode [1/2] (default: 1): " choice
        choice="${choice:-1}"

        if [[ "$choice" == "1" ]]; then
            DB_MODE="local"
            COMPOSE_PROFILES_VAL="local-db"
            PG_HOST="db"
            PG_PORT="5432"
            PG_SSLMODE="disable"

            local default_user="postgres"
            local default_db="valhalla_db"
            if existing_u="$(read_existing_env_var POSTGRES_USER)"; then
                default_user="$existing_u"
            fi
            if existing_d="$(read_existing_env_var POSTGRES_DB)"; then
                default_db="$existing_d"
            fi

            while true; do
                PG_USER="$(prompt_default "Local PostgreSQL username" "$default_user")"
                validate_no_ws_no_dash "PostgreSQL username" "$PG_USER" && break
            done
            while true; do
                PG_DB="$(prompt_default "Local PostgreSQL database name" "$default_db")"
                validate_no_ws_no_dash "PostgreSQL database name" "$PG_DB" && break
            done

            if existing_pw="$(read_existing_env_var POSTGRES_PASSWORD)" && [[ "$existing_pw" != "replace_with_strong_random_db_password" ]]; then
                local reuse_pw=""
                read -r -p "Existing POSTGRES_PASSWORD found in .env. Reuse it (recommended if data volume already exists)? [Y/n]: " reuse_pw
                if [[ "${reuse_pw,,}" != "n" && "${reuse_pw,,}" != "no" ]]; then
                    PG_PASSWORD="$existing_pw"
                fi
            fi

            if [[ -z "$PG_PASSWORD" ]]; then
                PG_PASSWORD="$(gen_db_password)"
                log_info "Generated strong random POSTGRES_PASSWORD."
            fi

            local enc_user enc_pw enc_db
            enc_user="$(url_encode "$PG_USER")"
            enc_pw="$(url_encode "$PG_PASSWORD")"
            enc_db="$(url_encode "$PG_DB")"
            DB_URL_VAL="postgresql+psycopg2://${enc_user}:${enc_pw}@db:5432/${enc_db}"
            return 0
        elif [[ "$choice" == "2" ]]; then
            while true; do
                log_step "External PostgreSQL Connection Details"
                while true; do
                    read -r -p "Database Host (hostname or IP): " PG_HOST
                    validate_no_ws_no_dash "Host" "$PG_HOST" || continue
                    if [[ "${PG_HOST,,}" == "localhost" || "$PG_HOST" == "127.0.0.1" ]]; then
                        log_warn "'$PG_HOST' inside Docker resolves to the container itself unless routed externally."
                    fi
                    break
                done

                while true; do
                    PG_PORT="$(prompt_default "Database Port" "5432")"
                    if [[ "$PG_PORT" =~ ^[0-9]+$ ]] && (( PG_PORT >= 1 && PG_PORT <= 65535 )); then
                        break
                    fi
                    log_warn "Port must be an integer between 1 and 65535."
                done

                while true; do
                    PG_DB="$(prompt_default "Database Name" "valhalla_db")"
                    validate_no_ws_no_dash "Database Name" "$PG_DB" && break
                done

                while true; do
                    read -r -p "Database Username: " PG_USER
                    validate_no_ws_no_dash "Username" "$PG_USER" && break
                done

                while true; do
                    read -r -s -p "Database Password: " PG_PASSWORD
                    printf '\n'
                    if [[ -n "$PG_PASSWORD" ]]; then
                        break
                    fi
                    log_warn "Password cannot be empty."
                done

                while true; do
                    echo "  SSL Modes: require (recommended) | verify-full | prefer | disable"
                    PG_SSLMODE="$(prompt_default "SSL Mode" "require")"
                    PG_SSLMODE="${PG_SSLMODE,,}"
                    case "$PG_SSLMODE" in
                        require|verify-full|prefer|disable|allow|verify-ca)
                            break
                            ;;
                        *)
                            log_warn "Invalid SSL mode '$PG_SSLMODE'. Choose require, verify-full, prefer, or disable."
                            ;;
                    esac
                done

                local preflight_rc=0
                set +e
                test_external_postgres "$PG_HOST" "$PG_PORT" "$PG_DB" "$PG_USER" "$PG_PASSWORD" "$PG_SSLMODE"
                preflight_rc=$?
                set -e

                if [[ "$preflight_rc" -eq 0 ]]; then
                    DB_MODE="external"
                    COMPOSE_PROFILES_VAL=""
                    local enc_user enc_pw enc_db
                    enc_user="$(url_encode "$PG_USER")"
                    enc_pw="$(url_encode "$PG_PASSWORD")"
                    enc_db="$(url_encode "$PG_DB")"
                    DB_URL_VAL="postgresql+psycopg2://${enc_user}:${enc_pw}@${PG_HOST}:${PG_PORT}/${enc_db}?sslmode=${PG_SSLMODE}"
                    return 0
                fi

                local retry_choice=""
                read -r -p "Pre-flight check did not pass. [R]etry external DB details, [M]ode menu, or [Q]uit? [R/m/q]: " retry_choice
                case "${retry_choice,,}" in
                    m)
                        break
                        ;;
                    q)
                        fail "Setup aborted cleanly before writing .env."
                        ;;
                    *)
                        continue
                        ;;
                esac
            done
        else
            log_warn "Please enter 1 or 2."
        fi
    done
}

check_prereqs
prompt_database_mode

log_step "Deployment Configuration"
APP_ENV="$(prompt_default "Environment (production / development)" "production")"
APP_DEBUG="$(prompt_default "Debug mode (True / False)" "False")"
APP_TZ="$(prompt_default "Default timezone" "Asia/Tehran")"
while true; do
    APP_PORT="$(prompt_default "Host HTTP port" "8000")"
    if [[ "$APP_PORT" =~ ^[0-9]+$ ]] && (( APP_PORT >= 1 && APP_PORT <= 65535 )); then
        break
    fi
    log_warn "Port must be between 1 and 65535."
done

SECRET_KEY_VAL=""
BACKUP_KEY_VAL=""
if [[ -f "$ENV_FILE" ]]; then
    if existing_sk="$(read_existing_env_var SECRET_KEY)" && [[ ${#existing_sk} -ge 32 && "$existing_sk" != replace_with_* && "$existing_sk" != dev-secret-key* ]]; then
        reuse_sk=""
        read -r -p "Existing strong SECRET_KEY detected in .env. Keep existing application keys? [Y/n]: " reuse_sk
        if [[ "${reuse_sk,,}" != "n" && "${reuse_sk,,}" != "no" ]]; then
            SECRET_KEY_VAL="$existing_sk"
            BACKUP_KEY_VAL="$(read_existing_env_var BACKUP_ENCRYPTION_KEY || true)"
        fi
    fi
fi
if [[ -z "$SECRET_KEY_VAL" ]]; then
    SECRET_KEY_VAL="$(gen_hex_secret)"
    log_info "Generated strong random SECRET_KEY."
fi
if [[ -z "$BACKUP_KEY_VAL" || "$BACKUP_KEY_VAL" == replace_with_* ]]; then
    BACKUP_KEY_VAL="$(gen_hex_secret)"
    log_info "Generated strong random BACKUP_ENCRYPTION_KEY."
fi

PROVISION_TUTOR="no"
TUTOR_USER=""
TUTOR_PASS=""
TUTOR_NAME=""

if [[ ! -f "$ENV_FILE" && ( "$DB_MODE" == "local" || "$EXT_EXISTING_TABLE_COUNT" -eq 0 ) ]]; then
    PROVISION_TUTOR="yes"
elif [[ "$DB_MODE" == "external" && "$EXT_EXISTING_TABLE_COUNT" -eq 0 ]]; then
    PROVISION_TUTOR="yes"
else
    create_tutor_prompt=""
    read -r -p "Create or update initial tutor account now? [y/N]: " create_tutor_prompt
    if [[ "${create_tutor_prompt,,}" == "y" || "${create_tutor_prompt,,}" == "yes" ]]; then
        PROVISION_TUTOR="yes"
    fi
fi

if [[ "$PROVISION_TUTOR" == "yes" ]]; then
    log_step "Initial Tutor Account"
    while true; do
        TUTOR_USER="$(prompt_default "Tutor username" "tutor")"
        validate_no_ws_no_dash "Tutor username" "$TUTOR_USER" && break
    done
    TUTOR_NAME="$(prompt_default "Tutor display name" "Valhalla Tutor")"
    while true; do
        read -r -s -p "Tutor password (min 8 chars): " TUTOR_PASS
        printf '\n'
        if [[ ${#TUTOR_PASS} -lt 8 ]]; then
            log_warn "Tutor password must be at least 8 characters."
            continue
        fi
        read -r -s -p "Confirm tutor password: " tutor_pass_confirm
        printf '\n'
        if [[ "$TUTOR_PASS" != "$tutor_pass_confirm" ]]; then
            log_warn "Passwords do not match. Please try again."
            continue
        fi
        break
    done
fi

log_step "Writing .env configuration"
if [[ -f "$ENV_FILE" ]]; then
    backup_ts="$(date -u '+%Y%m%dT%H%M%SZ')"
    backup_env="${ENV_FILE}.bak.${backup_ts}"
    cp "$ENV_FILE" "$backup_env"
    chmod 600 "$backup_env" 2>/dev/null || true
    log_info "Backed up previous .env to $backup_env"
fi

TMP_ENV="$(mktemp "${ENV_FILE}.tmp.XXXXXX")"
chmod 600 "$TMP_ENV"
{
    printf 'APP_NAME="Valhalla Tutor"\n'
    printf 'ENVIRONMENT=%s\n' "$APP_ENV"
    printf 'DEBUG=%s\n' "$APP_DEBUG"
    printf 'DEFAULT_TIMEZONE=%s\n' "$APP_TZ"
    printf 'PORT=%s\n' "$APP_PORT"
    printf 'WEB_CONCURRENCY=1\n'
    printf 'AUTO_MIGRATE=false\n'
    printf 'TRUSTED_PROXIES=127.0.0.1,::1,172.16.0.0/12,10.0.0.0/8\n'
    printf '\n'
    printf 'COMPOSE_PROFILES=%s\n' "$COMPOSE_PROFILES_VAL"
    printf 'POSTGRES_SERVER=%s\n' "$PG_HOST"
    printf 'POSTGRES_PORT=%s\n' "$PG_PORT"
    printf 'POSTGRES_USER=%s\n' "$PG_USER"
    if [[ "$DB_MODE" == "local" ]]; then
        printf 'POSTGRES_PASSWORD=%s\n' "$PG_PASSWORD"
    else
        printf 'POSTGRES_PASSWORD=\n'
    fi
    printf 'POSTGRES_DB=%s\n' "$PG_DB"
    printf 'DATABASE_URL=%s\n' "$DB_URL_VAL"
    printf '\n'
    printf 'SECRET_KEY=%s\n' "$SECRET_KEY_VAL"
    printf 'BACKUP_ENCRYPTION_KEY=%s\n' "$BACKUP_KEY_VAL"
} > "$TMP_ENV"
mv "$TMP_ENV" "$ENV_FILE"
chmod 600 "$ENV_FILE"
log_info "Wrote $ENV_FILE cleanly (permissions 0600)."

log_step "Building images and running initial database migrations"
if [[ "$DB_MODE" == "local" ]]; then
    compose up -d db
fi
compose --profile legacy build web
compose --profile legacy run --rm -T --no-deps --entrypoint "" web alembic upgrade head

log_step "Starting web service"
compose --profile legacy up -d --no-deps web

log_step "Waiting for /health/ready check"
HEALTH_URL="http://127.0.0.1:${APP_PORT}/health/ready"
HEALTH_OK=0
for attempt in $(seq 1 45); do
    if command -v curl >/dev/null 2>&1; then
        if curl -fsS "$HEALTH_URL" >/dev/null 2>&1; then
            HEALTH_OK=1
            break
        fi
    elif compose --profile legacy exec -T web curl -fsS "http://localhost:8000/health/ready" >/dev/null 2>&1; then
        HEALTH_OK=1
        break
    fi
    sleep 2
done

if [[ "$HEALTH_OK" -ne 1 ]]; then
    compose --profile legacy ps >&2 || true
    compose --profile legacy logs --tail=40 web >&2 || true
    fail "Application did not report HTTP 200 on /health/ready within 90 seconds."
fi
log_info "/health/ready returned HTTP 200 OK."

if [[ "$PROVISION_TUTOR" == "yes" ]]; then
    log_step "Provisioning initial tutor account & seeding default academic data"
    compose --profile legacy exec -T \
        -e VALHALLA_TUTOR_USER="$TUTOR_USER" \
        -e VALHALLA_TUTOR_PASS="$TUTOR_PASS" \
        -e VALHALLA_TUTOR_NAME="$TUTOR_NAME" \
        -e VALHALLA_TUTOR_TZ="$APP_TZ" \
        web python -c "
import os
from app.core.database import SessionLocal, ensure_current_engine
from app.services.academic_service import seed_default_academic_data
from app.services.tutor_provision import provision_tutor

ensure_current_engine()
db = SessionLocal()
try:
    tutor = provision_tutor(
        db=db,
        username=os.environ['VALHALLA_TUTOR_USER'],
        password=os.environ['VALHALLA_TUTOR_PASS'],
        full_name=os.environ.get('VALHALLA_TUTOR_NAME') or 'Valhalla Tutor',
        timezone=os.environ.get('VALHALLA_TUTOR_TZ') or 'Asia/Tehran',
    )
    seed_default_academic_data(db)
    print(f'Provisioned tutor: {tutor.username}')
finally:
    db.close()
"
fi

log_step "Valhalla Tutor Setup Complete"
printf '  Database Mode : %s\n' "$DB_MODE"
printf '  Database Host : %s:%s/%s (sslmode=%s)\n' "$PG_HOST" "$PG_PORT" "$PG_DB" "$PG_SSLMODE"
printf '  Application   : http://127.0.0.1:%s\n' "$APP_PORT"
printf '  Health Check  : %s\n' "$HEALTH_URL"
printf '  Management    : ./scripts/manage.sh status | update | logs\n'
printf '  Backups       : ./scripts/backup.sh\n'
