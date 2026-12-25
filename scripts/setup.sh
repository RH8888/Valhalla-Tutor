#!/usr/bin/env bash
set -euo pipefail

# Share deploy state and routing with manage.sh, including on repeated setup.
source "$(dirname "${BASH_SOURCE[0]}")/manage.sh"
umask 077

log_warn() {
    printf '    WARNING: %s\n' "$1" >&2
}

TMP_ENV=""
cleanup_setup() {
    if [[ -n "$TMP_ENV" && -f "$TMP_ENV" ]]; then
        rm -f "$TMP_ENV"
    fi
}
trap cleanup_setup EXIT
trap 'printf "\nERROR: Setup interrupted or failed at line %d.\n" "$LINENO" >&2' ERR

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
    val="$(sed -nE "s/^[[:space:]]*(export[[:space:]]+)?${key}[[:space:]]*=[[:space:]]*//p" "$ENV_FILE" | tail -n 1)"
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

            PG_PASSWORD="$(gen_db_password)"
            log_info "Generated strong random POSTGRES_PASSWORD."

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
                test_external_postgres "$PG_HOST" "$PG_PORT" "$PG_DB" "$PG_USER" "$PG_PASSWORD" "$PG_SSLMODE" || preflight_rc=$?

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

# Only bootstrap an incomplete configuration. Never source dotenv as shell code.
write_initial_config() {
    local key line backup template="$ENV_FILE"
    local -A changes=(
        [POSTGRES_SERVER]="$PG_HOST" [POSTGRES_PORT]="$PG_PORT"
        [POSTGRES_USER]="$PG_USER" [POSTGRES_DB]="$PG_DB"
        [POSTGRES_PASSWORD]="" [DATABASE_URL]="$DB_URL_VAL"
        [COMPOSE_PROFILES]="$COMPOSE_PROFILES_VAL"
        [ENVIRONMENT]="$APP_ENV" [DEBUG]="$APP_DEBUG" [DEFAULT_TIMEZONE]="$APP_TZ"
        [BLUE_PORT]="$BLUE_PORT" [GREEN_PORT]="$GREEN_PORT"
    )
    if [[ "$DB_MODE" == local ]]; then
        changes[POSTGRES_PASSWORD]="$PG_PASSWORD"
    fi
    if [[ -z "$existing_secret" || "$existing_secret" == replace_with_* ]]; then
        changes[SECRET_KEY]="$(gen_hex_secret)"
        if ! read_existing_env_var BACKUP_ENCRYPTION_KEY >/dev/null; then
            changes[BACKUP_ENCRYPTION_KEY]="$(gen_hex_secret)"
        fi
    fi
    TMP_ENV="$(mktemp "${ENV_FILE}.tmp.XXXXXX")"
    [[ -f "$template" ]] || template="$PROJECT_ROOT/.env.example"
    while IFS= read -r line || [[ -n "$line" ]]; do
        if [[ "$line" =~ ^[[:space:]]*(export[[:space:]]+)?([A-Za-z_][A-Za-z_0-9]*)[[:space:]]*= ]]; then
            key="${BASH_REMATCH[2]}"
            [[ ! -v "changes[$key]" ]] || continue
        fi
        printf '%s\n' "$line"
    done < "$template" > "$TMP_ENV"
    for key in "${!changes[@]}"; do
        printf '%s=%s\n' "$key" "${changes[$key]}"
    done >> "$TMP_ENV"
    if [[ -f "$ENV_FILE" ]]; then
        backup="$(mktemp "${ENV_FILE}.bak.XXXXXX")"
        cat "$ENV_FILE" > "$backup"
        log_info "Saved original configuration to $backup"
    fi
    mv "$TMP_ENV" "$ENV_FILE"
    TMP_ENV=""
}

check_prereqs
require_prereqs
command -v nginx >/dev/null || fail "Install and start Nginx before running setup."
acquire_deploy_lock
acquire_compose_lock

existing_secret="$(read_existing_env_var SECRET_KEY || true)"
existing_password="$(read_existing_env_var POSTGRES_PASSWORD || true)"
configured=false
if read_existing_env_var DATABASE_URL >/dev/null || [[ -n "$existing_password" && "$existing_password" != replace_with_* ]]; then
    configured=true
    [[ -n "$existing_secret" && "$existing_secret" != replace_with_* ]] || fail "Restore the original SECRET_KEY before continuing with an existing database."
    log_info "Reusing existing configuration, including database credentials and encryption keys."
    APP_TZ="$(read_env_var DEFAULT_TIMEZONE Asia/Tehran)"
else
    prompt_database_mode
    log_step "Deployment Configuration"
    APP_ENV="$(prompt_default "Environment (production / development)" "$(read_existing_env_var ENVIRONMENT || echo production)")"
    APP_DEBUG="$(prompt_default "Debug mode (True / False)" "$(read_existing_env_var DEBUG || echo False)")"
    APP_TZ="$(prompt_default "Default timezone" "$(read_existing_env_var DEFAULT_TIMEZONE || echo Asia/Tehran)")"
    BLUE_PORT="$(prompt_default "Blue loopback port" "$BLUE_PORT")"
fi
for port in "$BLUE_PORT" "$GREEN_PORT"; do
    [[ "$port" =~ ^[1-9][0-9]{0,4}$ ]] && (( port <= 65535 )) || fail "Invalid blue/green port."
done
[[ "$BLUE_PORT" != "$GREEN_PORT" ]] || fail "Blue and green ports must differ."

PROVISION_TUTOR="no"
TUTOR_USER=""
TUTOR_PASS=""
TUTOR_NAME=""

if [[ "$configured" == false && "$EXT_EXISTING_TABLE_COUNT" -eq 0 ]]; then
    PROVISION_TUTOR="yes"
elif [[ -t 0 ]]; then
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

if [[ "$configured" == false ]]; then
    write_initial_config
fi
compose --profile blue --profile green config --quiet
running="$(compose --profile '*' ps --services --status running --status restarting --status paused)"
slot="$(read_saved_or_default_slot)"
case "$slot" in
    blue|green) ;;
    *) fail "Use manage.sh update to transition an existing legacy service." ;;
esac
svc="$(slot_service "$slot")"
port="$(slot_port "$slot")"
for writer in web web_blue web_green; do
    if [[ "$writer" != "$svc" ]] && grep -qx "$writer" <<< "$running"; then
        fail "Unexpected writer $writer. Resolve the active slot before setup."
    fi
done
if grep -qx "$svc" <<< "$running"; then
    log_info "Keeping the existing $slot service. Use manage.sh update for upgrades."
    assert_no_incomplete_markers "$slot"
else
    log_step "Preparing $slot service"
    compose --profile "$slot" build "$svc"
    assert_no_incomplete_markers "$slot"
    wait_for_db
    run_migration_plan "$slot" || fail "Cannot verify the current database schema."
    case "$PLAN_STATUS" in
        uninitialized)
            # Missing revision metadata alone does not establish an empty database.
            run_helper_in_slot "$slot" python -c '
from sqlalchemy import inspect
from app.core.database import ensure_current_engine
if set(inspect(ensure_current_engine()).get_table_names()) - {"alembic_version"}:
    raise SystemExit("Existing tables without a schema revision. Inspect the database before setup.")
'
            run_helper_in_slot "$slot" alembic upgrade head
            ;;
        ok) ;;
        *) fail "Existing database requires a guarded upgrade. Use manage.sh update." ;;
    esac
    run_helper_in_slot "$slot" python -m app.cli check-schema
    compose --profile "$slot" up -d --no-deps --no-build "$svc"
fi
wait_for_slot_health "$slot" "$HEALTH_WAIT_SECONDS" 0 || fail "Slot $slot failed readiness."
HEALTH_URL="http://127.0.0.1:$port/health/ready"

if [[ "$PROVISION_TUTOR" == "yes" ]]; then
    log_step "Provisioning initial tutor account & seeding default academic data"
    compose --profile "$slot" exec -T \
        -e VALHALLA_TUTOR_USER="$TUTOR_USER" \
        -e VALHALLA_TUTOR_PASS="$TUTOR_PASS" \
        -e VALHALLA_TUTOR_NAME="$TUTOR_NAME" \
        -e VALHALLA_TUTOR_TZ="$APP_TZ" \
        "$svc" python -c "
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

if [[ -t 0 ]]; then
    brand_prompt=""
    read -r -p "Configure custom organization branding now? [y/N]: " brand_prompt
    if [[ "${brand_prompt,,}" == "y" || "${brand_prompt,,}" == "yes" ]]; then
        log_step "Optional White-Label Branding"
        B_ORG_FA="$(prompt_default "Organization name (Persian)" "سامانه آموزش وال‌هالا")"
        B_ORG_EN="$(prompt_default "Organization name (English)" "Valhalla Education")"
        B_APP_FA="$(prompt_default "App display name (Persian)" "والهالا توتور")"
        B_APP_EN="$(prompt_default "App display name (English)" "Valhalla Tutor")"
        B_SHORT="$(prompt_default "Short name (PWA)" "Valhalla")"
        B_TAG_FA="$(prompt_default "Tagline (Persian)" "سامانه هوشمند برنامه‌ریزی تحصیلی")"
        B_TAG_EN="$(prompt_default "Tagline (English)" "Smart Academic Planning & Tutoring Platform")"
        B_COLOR_1="$(prompt_default "Primary brand hex color" "#4f46e5")"
        B_COLOR_2="$(prompt_default "Secondary brand hex color" "#1e40af")"
        read -r -p "Support email (optional, Enter to skip): " B_EMAIL
        read -r -p "Website URL (optional, Enter to skip): " B_WEB
        compose --profile "$slot" exec -T \
            -e VALHALLA_BRAND_ORG_NAME_FA="$B_ORG_FA" \
            -e VALHALLA_BRAND_ORG_NAME_EN="$B_ORG_EN" \
            -e VALHALLA_BRAND_APP_NAME_FA="$B_APP_FA" \
            -e VALHALLA_BRAND_APP_NAME_EN="$B_APP_EN" \
            -e VALHALLA_BRAND_SHORT_NAME="$B_SHORT" \
            -e VALHALLA_BRAND_TAGLINE_FA="$B_TAG_FA" \
            -e VALHALLA_BRAND_TAGLINE_EN="$B_TAG_EN" \
            -e VALHALLA_BRAND_PRIMARY_COLOR="$B_COLOR_1" \
            -e VALHALLA_BRAND_SECONDARY_COLOR="$B_COLOR_2" \
            -e VALHALLA_BRAND_SUPPORT_EMAIL="$B_EMAIL" \
            -e VALHALLA_BRAND_WEBSITE_URL="$B_WEB" \
            "$svc" python -m app.services.branding_service --apply-env \
            || log_warn "Branding setup skipped due to invalid input. You can edit it anytime in Settings > Branding."
    fi
fi

switch_nginx_upstream "$port"
record_active_slot "$slot"
log_step "Valhalla Tutor Setup Complete"
printf '  Active slot   : %s (127.0.0.1:%s)\n' "$slot" "$port"
printf '  Health Check  : %s\n' "$HEALTH_URL"
printf '  Management    : bash scripts/manage.sh status | update | logs\n'
printf '  Backups       : bash scripts/backup.sh\n'
log_info "Configure the Nginx site and TLS, PUBLIC_BASE_URL and BACKUP_AGE_RECIPIENT before enabling external integrations."
