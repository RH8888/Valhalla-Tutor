from contextlib import contextmanager
from dataclasses import dataclass
import logging
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import threading
from typing import Any, Dict, Iterator, List, Optional, Tuple

import psycopg2
from sqlalchemy import text
from sqlalchemy.engine.url import make_url

from app.core.config import settings
from app.core.database import check_db_connectivity, reload_database_engine
from app.core.db_runtime import (
    MAX_SUPPORTED_POSTGRES_MAJOR,
    MIN_POSTGRES_MAJOR,
    VALID_SSL_MODES,
    clear_migration_lock,
    get_data_dir,
    get_effective_db_info,
    get_env_db_info,
    get_migration_mutex_path,
    load_runtime_db_config,
    reset_runtime_db_config,
    save_runtime_db_config,
    select_pg_migration_tools,
    select_pg_tool_for_server,
    write_migration_lock,
)
from app.core.timezone import now_utc

logger = logging.getLogger(__name__)

MIN_POSTGRES_VERSION_NUM = MIN_POSTGRES_MAJOR * 10000  # PostgreSQL 15+
MAX_POSTGRES_VERSION_NUM = (MAX_SUPPORTED_POSTGRES_MAJOR + 1) * 10000 - 1  # Up through PG 19.x
_TX_TIMEOUT_SET_RE = re.compile(r"^\s*SET\s+transaction_timeout\s*=.*;\s*$", re.IGNORECASE)
_DOWNGRADE_DDL_START_RE = re.compile(r"^\s*(?:DROP\s+|ALTER\s+TABLE\b)", re.IGNORECASE)
_DOWNGRADE_FK_PRECLEAN_SQL = """\
DO $$
DECLARE
    r record;
BEGIN
    FOR r IN
        SELECT n.nspname AS schema_name,
               c.relname AS table_name,
               con.conname AS constraint_name
        FROM pg_catalog.pg_constraint con
        JOIN pg_catalog.pg_class c ON c.oid = con.conrelid
        JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
        WHERE con.contype = 'f'
          AND n.nspname = 'public'
    LOOP
        EXECUTE pg_catalog.format(
            'ALTER TABLE %I.%I DROP CONSTRAINT IF EXISTS %I',
            r.schema_name,
            r.table_name,
            r.constraint_name
        );
    END LOOP;
END
$$;
"""


def _prepare_downgrade_sql(raw_sql_path: Path, clean_sql_path: Path) -> None:
    """
    Prepare pg_restore SQL for PG 17-19 -> PG 16 downgrade:
    1. Strip PG 17+ `SET transaction_timeout` statements unsupported on PG 16.
    2. Drop existing public-schema foreign keys (without CASCADE) before pg_restore's
       DROP statements so stale/reordered target FKs cannot block PK/table drops.
    """
    preclean_injected = False
    with (
        open(raw_sql_path, "r", encoding="utf-8", errors="replace") as src_f,
        open(clean_sql_path, "w", encoding="utf-8") as dst_f,
    ):
        for line in src_f:
            if _TX_TIMEOUT_SET_RE.match(line):
                continue
            if not preclean_injected and _DOWNGRADE_DDL_START_RE.match(line):
                dst_f.write(_DOWNGRADE_FK_PRECLEAN_SQL)
                preclean_injected = True
            dst_f.write(line)
CONNECT_TIMEOUT_SECONDS = 8
CORE_VERIFICATION_TABLES: Tuple[str, ...] = (
    "users",
    "user_sessions",
    "study_plans",
    "plan_assignments",
    "exams",
    "practice_exams",
    "tutor_meetings",
    "messages",
)

_DB_URL_CRED_RE = re.compile(
    r"(postgres(?:ql)?(?:\+[A-Za-z0-9_]+)?://[^:\s@/]+:)[^\s@]+(@)"
)
_PGPASS_ENV_RE = re.compile(r"(PGPASSWORD\s*=\s*)(\S+)", re.IGNORECASE)
_INPROCESS_MIGRATION_LOCK = threading.Lock()


class DbMigrationError(Exception):
    """Raised when pre-flight check, dump, restore, verification, or cutover fails."""


class DbMigrationValidationError(ValueError):
    """Raised when target database parameters fail strict validation."""


@dataclass(frozen=True)
class TargetDbConfig:
    host: str
    port: int
    dbname: str
    user: str
    password: str
    sslmode: str


@dataclass(frozen=True)
class PreflightCheckItem:
    key: str
    label: str
    passed: bool
    detail: str


@dataclass(frozen=True)
class PreflightResult:
    ok: bool
    pg_version: Optional[str]
    pg_version_num: Optional[int]
    table_count: Optional[int]
    checks: List[PreflightCheckItem]
    error: Optional[str] = None


@dataclass(frozen=True)
class MigrationResult:
    ok: bool
    message: str
    generation: int
    host: str
    port: int
    dbname: str
    user: str
    sslmode: str
    alembic_version: Optional[str]
    verified_tables: Dict[str, int]


def sanitize_db_error(message: object, *passwords: Optional[str]) -> str:
    """Redact credentials, connection URLs, and literal passwords from error messages."""
    cleaned = _DB_URL_CRED_RE.sub(r"\1[REDACTED]\2", str(message or ""))
    cleaned = _PGPASS_ENV_RE.sub(r"\1[REDACTED]", cleaned)
    candidates: List[str] = list(passwords)

    env_pwd = (settings.POSTGRES_PASSWORD or "").strip()
    if env_pwd:
        candidates.append(env_pwd)
    try:
        info = get_effective_db_info(include_secrets=True)
        if info.password:
            candidates.append(info.password)
    except Exception:
        pass

    for pwd in candidates:
        if pwd and len(pwd) >= 1:
            cleaned = cleaned.replace(pwd, "[REDACTED]")
    return cleaned[:480]


def _validate_identifier_field(raw: Optional[str], field_label: str, *, max_len: int) -> str:
    val = (raw or "").strip()
    if not val:
        raise DbMigrationValidationError(f"{field_label} is required.")
    if len(val) > max_len:
        raise DbMigrationValidationError(f"{field_label} must not exceed {max_len} characters.")
    if val.startswith("-"):
        raise DbMigrationValidationError(f"{field_label} cannot start with '-'.")
    if any(ch.isspace() or ord(ch) < 32 or ch in ("/", "\\", "\x00") for ch in val):
        raise DbMigrationValidationError(f"{field_label} contains invalid whitespace or control characters.")
    return val


def validate_target_db_config(
    *,
    host: Optional[str],
    port: Any,
    dbname: Optional[str],
    user: Optional[str],
    password: Optional[str],
    sslmode: Optional[str],
    enforce_different_from_active: bool = True,
) -> TargetDbConfig:
    """Validate target PostgreSQL server parameters strictly to prevent CLI/DSN injection."""
    clean_host = _validate_identifier_field(host, "Database host", max_len=255)
    clean_dbname = _validate_identifier_field(dbname, "Database name", max_len=128)
    clean_user = _validate_identifier_field(user, "Database username", max_len=128)

    try:
        parsed_port = int(str(port).strip())
    except (TypeError, ValueError):
        raise DbMigrationValidationError("Database port must be a valid integer between 1 and 65535.")
    if not (1 <= parsed_port <= 65535):
        raise DbMigrationValidationError("Database port must be a valid integer between 1 and 65535.")

    clean_ssl = (sslmode or "require").strip().lower()
    if clean_ssl not in VALID_SSL_MODES:
        raise DbMigrationValidationError("Unsupported SSL mode selected.")

    raw_password = "" if password is None else str(password)
    if not raw_password:
        raise DbMigrationValidationError("Database password is required.")
    if "\x00" in raw_password:
        raise DbMigrationValidationError("Database password contains invalid characters.")

    if enforce_different_from_active:
        current = get_effective_db_info(include_secrets=False)
        if (
            clean_host.lower() == current.host.lower()
            and parsed_port == current.port
            and clean_dbname == current.dbname
        ):
            raise DbMigrationValidationError(
                "Target database must be different from the currently active database."
            )

    return TargetDbConfig(
        host=clean_host,
        port=parsed_port,
        dbname=clean_dbname,
        user=clean_user,
        password=raw_password,
        sslmode=clean_ssl,
    )


def _connect_pg(
    *,
    host: str,
    port: int,
    dbname: str,
    user: str,
    password: str,
    sslmode: str,
    timeout: int = CONNECT_TIMEOUT_SECONDS,
):
    return psycopg2.connect(
        host=host,
        port=int(port),
        dbname=dbname,
        user=user,
        password=password,
        sslmode=sslmode,
        connect_timeout=timeout,
    )


def _format_bytes(size_bytes: int) -> str:
    val = float(max(0, size_bytes))
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if val < 1024.0 or unit == "TB":
            return f"{val:.1f} {unit}" if unit != "B" else f"{int(val)} B"
        val /= 1024.0
    return f"{int(size_bytes)} B"


def get_active_database_status() -> Dict[str, Any]:
    """Inspect active database info, health, PostgreSQL version, and approximate size (never exposes password)."""
    info = get_effective_db_info(include_secrets=True)
    healthy, health_err = check_db_connectivity()
    pg_version: Optional[str] = None
    size_pretty: Optional[str] = None
    is_postgres = bool(info.url and info.url.startswith("postgresql"))

    if healthy and is_postgres:
        try:
            conn = _connect_pg(
                host=info.host,
                port=info.port,
                dbname=info.dbname,
                user=info.user,
                password=info.password or "",
                sslmode=info.sslmode,
                timeout=4,
            )
            try:
                with conn.cursor() as cur:
                    cur.execute("SELECT version(), pg_database_size(current_database())")
                    row = cur.fetchone()
                    if row:
                        full_ver = str(row[0] or "")
                        pg_version = " ".join(full_ver.split()[:2]) if full_ver else None
                        if row[1] is not None:
                            size_pretty = _format_bytes(int(row[1]))
            finally:
                conn.close()
        except Exception as exc:
            logger.debug("Unable to fetch detailed Postgres stats: %s", sanitize_db_error(exc, info.password))

    return {
        "source": info.source,
        "mode": info.mode,
        "host": info.host,
        "port": info.port,
        "dbname": info.dbname,
        "user": info.user,
        "sslmode": info.sslmode,
        "generation": info.generation,
        "updated_at": info.updated_at,
        "healthy": healthy,
        "pg_version": pg_version,
        "size_pretty": size_pretty,
        "error": sanitize_db_error(health_err, info.password) if health_err else None,
        "is_postgres": is_postgres,
    }


def _get_source_pg_major(source_info: Any) -> int:
    """Detect active source PostgreSQL major version; raise sanitized DbMigrationError on failure."""
    conn = None
    try:
        conn = _connect_pg(
            host=source_info.host,
            port=source_info.port,
            dbname=source_info.dbname,
            user=source_info.user,
            password=source_info.password or "",
            sslmode=source_info.sslmode,
            timeout=3,
        )
        with conn.cursor() as cur:
            cur.execute("SELECT current_setting('server_version_num')::int")
            row = cur.fetchone()
            if row and row[0] is not None:
                major = int(row[0]) // 10000
                if major > 0:
                    return major
        raise DbMigrationError("Source PostgreSQL server returned an empty or invalid server_version_num.")
    except DbMigrationError:
        raise
    except Exception as exc:
        safe_err = sanitize_db_error(exc, getattr(source_info, "password", None))
        logger.warning(
            "Failed to detect source PostgreSQL version (%s:%s/%s, sslmode=%s): %s",
            getattr(source_info, "host", "?"),
            getattr(source_info, "port", "?"),
            getattr(source_info, "dbname", "?"),
            getattr(source_info, "sslmode", "?"),
            safe_err,
        )
        raise DbMigrationError(f"Unable to detect source PostgreSQL version: {safe_err}") from exc
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


def _run_preflight_checks(
    target: TargetDbConfig,
    *,
    require_empty: bool = True,
    check_client_tool: bool = True,
) -> PreflightResult:
    """
    Inspect a target PostgreSQL server:
    1. Network/TCP, authentication, and SSL connectivity
    2. PostgreSQL server version 15–19 (& compatible local client tools when migrating forward)
    3. DDL / CREATE privileges on public schema and temp tables
    4. Optionally verify target public schema is empty (0 base tables)
    """
    checks: List[PreflightCheckItem] = []
    pg_version: Optional[str] = None
    pg_version_num: Optional[int] = None
    table_count: Optional[int] = None

    conn = None
    try:
        conn = _connect_pg(
            host=target.host,
            port=target.port,
            dbname=target.dbname,
            user=target.user,
            password=target.password,
            sslmode=target.sslmode,
        )
        conn.autocommit = True
        with conn.cursor() as cur:
            cur.execute("SELECT 1")
            checks.append(
                PreflightCheckItem(
                    key="connectivity",
                    label="Network, Authentication & SSL",
                    passed=True,
                    detail=f"Connected to {target.host}:{target.port}/{target.dbname} (sslmode={target.sslmode}).",
                )
            )

            cur.execute("SELECT version(), current_setting('server_version_num')::int")
            row = cur.fetchone()
            full_ver = str(row[0] or "") if row else ""
            pg_version = " ".join(full_ver.split()[:2]) if full_ver else "PostgreSQL"
            pg_version_num = int(row[1]) if row and row[1] is not None else 0
            target_major = pg_version_num // 10000 if pg_version_num > 0 else 0
            ver_in_range = MIN_POSTGRES_VERSION_NUM <= pg_version_num <= MAX_POSTGRES_VERSION_NUM
            client_err: Optional[str] = None
            if check_client_tool and ver_in_range and target_major > 0 and shutil.which("pg_restore"):
                _, _, client_err = select_pg_tool_for_server(
                    "pg_restore",
                    target_major,
                    which_fn=shutil.which,
                )
            ver_ok = ver_in_range and client_err is None
            if not ver_in_range:
                ver_detail = f"Detected {pg_version}; PostgreSQL 15–19 is required."
            elif client_err:
                ver_detail = client_err
            else:
                ver_detail = f"Detected {pg_version}."
            checks.append(
                PreflightCheckItem(
                    key="version",
                    label="PostgreSQL Version Compatibility (15–19)",
                    passed=ver_ok,
                    detail=ver_detail,
                )
            )

            priv_ok = False
            priv_detail = ""
            try:
                cur.execute("SELECT has_schema_privilege(current_user, 'public', 'CREATE')")
                has_create = bool(cur.fetchone()[0])
                cur.execute("CREATE TEMP TABLE _valhalla_preflight_chk (id integer)")
                cur.execute("DROP TABLE _valhalla_preflight_chk")
                if has_create:
                    priv_ok = True
                    priv_detail = "User has CREATE privileges on public schema and temp tables."
                else:
                    priv_detail = "User lacks CREATE privilege on schema 'public'."
            except Exception as priv_exc:
                priv_detail = sanitize_db_error(priv_exc, target.password)

            checks.append(
                PreflightCheckItem(
                    key="privileges",
                    label="DDL & Write Privileges",
                    passed=priv_ok,
                    detail=priv_detail,
                )
            )

            if require_empty:
                cur.execute(
                    "SELECT COUNT(*) FROM information_schema.tables "
                    "WHERE table_schema = 'public' AND table_type = 'BASE TABLE'"
                )
                table_count = int(cur.fetchone()[0])
                empty_ok = table_count == 0
                checks.append(
                    PreflightCheckItem(
                        key="empty_target",
                        label="Empty Target Database",
                        passed=empty_ok,
                        detail=(
                            "Target schema 'public' is empty (0 tables)."
                            if empty_ok
                            else f"Target schema 'public' already has {table_count} table(s). Use an empty database."
                        ),
                    )
                )

        all_passed = all(c.passed for c in checks)
        err_msg = None if all_passed else next((c.detail for c in checks if not c.passed), "Pre-flight check failed.")
        return PreflightResult(
            ok=all_passed,
            pg_version=pg_version,
            pg_version_num=pg_version_num,
            table_count=table_count,
            checks=checks,
            error=err_msg,
        )
    except Exception as exc:
        err = sanitize_db_error(exc, target.password)
        checks.append(
            PreflightCheckItem(
                key="connectivity",
                label="Network, Authentication & SSL",
                passed=False,
                detail=err,
            )
        )
        return PreflightResult(
            ok=False,
            pg_version=pg_version,
            pg_version_num=pg_version_num,
            table_count=table_count,
            checks=checks,
            error=err,
        )
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


def test_target_database(target: TargetDbConfig) -> PreflightResult:
    """
    Run read-only/temp-table pre-flight verification against a target PostgreSQL server:
    1. Network/TCP, authentication, and SSL connectivity
    2. PostgreSQL server version 15–19 & compatible local client tools
    3. DDL / CREATE privileges on public schema and temp tables
    4. Target public schema is empty (0 base tables)
    """
    return _run_preflight_checks(target, require_empty=True, check_client_tool=True)


@contextmanager
def _acquire_migration_mutex() -> Iterator[None]:
    """Acquire both an in-process lock and a cross-worker OS file lock + maintenance lock file."""
    if not _INPROCESS_MIGRATION_LOCK.acquire(blocking=False):
        raise DbMigrationError("Another database migration is already in progress.")

    data_dir = get_data_dir()
    data_dir.mkdir(parents=True, exist_ok=True)
    mutex_path = get_migration_mutex_path()
    fd: Optional[int] = None
    locked_os = False

    try:
        fd = os.open(str(mutex_path), os.O_CREAT | os.O_RDWR, 0o600)
        try:
            import fcntl  # POSIX

            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                locked_os = True
            except BlockingIOError as exc:
                raise DbMigrationError("Another database migration is already in progress.") from exc
        except ImportError:
            pass

        write_migration_lock()
        yield
    finally:
        try:
            clear_migration_lock()
        except Exception:
            logger.exception("Failed to remove database migration maintenance lock file")
        if fd is not None:
            if locked_os:
                try:
                    import fcntl

                    fcntl.flock(fd, fcntl.LOCK_UN)
                except Exception:
                    pass
            try:
                os.close(fd)
            except Exception:
                pass
        _INPROCESS_MIGRATION_LOCK.release()


def _run_pg_tool(
    cmd: List[str],
    *,
    password: str,
    sslmode: str,
    tool_name: str,
    other_secrets: Tuple[Optional[str], ...] = (),
) -> None:
    env = os.environ.copy()
    env["PGPASSWORD"] = password
    if sslmode:
        env["PGSSLMODE"] = sslmode
    try:
        proc = subprocess.run(
            cmd,
            check=True,
            capture_output=True,
            env=env,
        )
        if getattr(proc, "returncode", 0) != 0:
            raise subprocess.CalledProcessError(
                proc.returncode,
                cmd,
                output=getattr(proc, "stdout", None),
                stderr=getattr(proc, "stderr", None),
            )
    except subprocess.CalledProcessError as exc:
        stderr_txt = ""
        if exc.stderr:
            stderr_txt = (
                exc.stderr.decode("utf-8", errors="replace")
                if isinstance(exc.stderr, bytes)
                else str(exc.stderr)
            )
        detail = f"{tool_name} failed with exit code {exc.returncode}"
        if stderr_txt.strip():
            detail = f"{detail}: {stderr_txt.strip()}"
        raise DbMigrationError(sanitize_db_error(detail, password, *other_secrets)) from exc


def _verify_source_and_target_integrity(
    *,
    source_info: Any,
    target: TargetDbConfig,
) -> Tuple[Optional[str], Dict[str, int]]:
    """Verify alembic_version and core table row counts match between source and target DBs."""
    src_conn = None
    dst_conn = None
    try:
        src_conn = _connect_pg(
            host=source_info.host,
            port=source_info.port,
            dbname=source_info.dbname,
            user=source_info.user,
            password=source_info.password or "",
            sslmode=source_info.sslmode,
        )
        dst_conn = _connect_pg(
            host=target.host,
            port=target.port,
            dbname=target.dbname,
            user=target.user,
            password=target.password,
            sslmode=target.sslmode,
        )

        with src_conn.cursor() as s_cur, dst_conn.cursor() as d_cur:
            s_cur.execute("SELECT version_num FROM alembic_version LIMIT 1")
            s_rev_row = s_cur.fetchone()
            d_cur.execute("SELECT version_num FROM alembic_version LIMIT 1")
            d_rev_row = d_cur.fetchone()

            s_rev = str(s_rev_row[0]) if s_rev_row and s_rev_row[0] else None
            d_rev = str(d_rev_row[0]) if d_rev_row and d_rev_row[0] else None
            if not s_rev or s_rev != d_rev:
                raise DbMigrationError(
                    f"Post-transfer verification failed: alembic_version mismatch (source={s_rev}, target={d_rev})."
                )

            verified_counts: Dict[str, int] = {}
            for table_name in CORE_VERIFICATION_TABLES:
                s_cur.execute(
                    "SELECT COUNT(*) FROM information_schema.tables "
                    "WHERE table_schema = 'public' AND table_name = %s",
                    (table_name,),
                )
                if int(s_cur.fetchone()[0]) == 0:
                    continue

                d_cur.execute(
                    "SELECT COUNT(*) FROM information_schema.tables "
                    "WHERE table_schema = 'public' AND table_name = %s",
                    (table_name,),
                )
                if int(d_cur.fetchone()[0]) == 0:
                    raise DbMigrationError(
                        f"Post-transfer verification failed: table '{table_name}' missing on target database."
                    )

                s_cur.execute(f'SELECT COUNT(*) FROM "{table_name}"')
                s_cnt = int(s_cur.fetchone()[0])
                d_cur.execute(f'SELECT COUNT(*) FROM "{table_name}"')
                d_cnt = int(d_cur.fetchone()[0])
                if s_cnt != d_cnt:
                    raise DbMigrationError(
                        f"Post-transfer verification failed: row count mismatch on '{table_name}' (source={s_cnt}, target={d_cnt})."
                    )
                verified_counts[table_name] = d_cnt

            return d_rev, verified_counts
    finally:
        for conn in (src_conn, dst_conn):
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass


def _create_private_temp_file(prefix: str, suffix: str) -> Path:
    tmp_dir = "/tmp" if os.path.isdir("/tmp") else tempfile.gettempdir()
    fd, name = tempfile.mkstemp(prefix=prefix, suffix=suffix, dir=tmp_dir)
    os.close(fd)
    path = Path(name)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
    return path


def _cleanup_paths(*paths: Optional[Path]) -> None:
    for path in paths:
        if path is not None and path.exists():
            try:
                path.unlink()
            except OSError:
                logger.warning("Failed to remove temporary file: %s", path)


def _dump_source_database(
    source_info: Any,
    *,
    pg_dump_bin: str,
    other_secrets: Tuple[Optional[str], ...] = (),
) -> Path:
    dump_path = _create_private_temp_file("valhalla_db_mig_", ".dump")
    try:
        dump_cmd = [
            pg_dump_bin,
            "-h",
            source_info.host,
            "-p",
            str(source_info.port),
            "-U",
            source_info.user,
            "-d",
            source_info.dbname,
            "--format=custom",
            "--no-owner",
            "--no-acl",
            "-f",
            str(dump_path),
        ]
        _run_pg_tool(
            dump_cmd,
            password=source_info.password or "",
            sslmode=source_info.sslmode,
            tool_name="pg_dump",
            other_secrets=other_secrets,
        )
        if not dump_path.exists() or dump_path.stat().st_size == 0:
            raise DbMigrationError("Source database dump produced an empty archive.")
        return dump_path
    except Exception:
        _cleanup_paths(dump_path)
        raise


def _commit_cutover_and_verify(
    target: TargetDbConfig,
    *,
    source_info: Any,
    previous_runtime_cfg: Any,
    revert_to_env: bool = False,
) -> int:
    if revert_to_env:
        reset_runtime_db_config()
        new_generation = 0
    else:
        new_cfg = save_runtime_db_config(
            host=target.host,
            port=target.port,
            dbname=target.dbname,
            user=target.user,
            password=target.password,
            sslmode=target.sslmode,
        )
        new_generation = new_cfg.generation

    try:
        reload_database_engine(force=True)
        ok_live, live_err = check_db_connectivity()
        if not ok_live:
            raise DbMigrationError(f"Cutover health check failed: {live_err}")
        from app.core.database import SessionLocal

        with SessionLocal() as check_db:
            check_db.execute(text("SELECT COUNT(*) FROM users")).scalar()
        return new_generation
    except Exception as cutover_exc:
        if previous_runtime_cfg is not None:
            save_runtime_db_config(
                host=previous_runtime_cfg.host,
                port=previous_runtime_cfg.port,
                dbname=previous_runtime_cfg.dbname,
                user=previous_runtime_cfg.user,
                password=previous_runtime_cfg.password,
                sslmode=previous_runtime_cfg.sslmode,
            )
        else:
            reset_runtime_db_config()
        reload_database_engine(force=True)
        raise DbMigrationError(
            sanitize_db_error(cutover_exc, target.password, source_info.password)
        ) from cutover_exc


def migrate_to_target_database(target: TargetDbConfig) -> MigrationResult:
    """
    Safely dump the currently active PostgreSQL database, restore it to `target`,
    verify schema version and core row counts, and atomically cut over the runtime DB config.
    Never modifies runtime config if any step fails, and always clears locks and temp dumps.
    """
    source_info = get_effective_db_info(include_secrets=True)
    if not source_info.url or not source_info.url.startswith("postgresql"):
        raise DbMigrationError("Live database migration is only supported when running on PostgreSQL.")

    if not shutil.which("pg_dump") or not shutil.which("pg_restore"):
        raise DbMigrationError("pg_dump and pg_restore client tools are required in the application container.")

    previous_runtime_cfg = load_runtime_db_config()
    dump_path: Optional[Path] = None

    with _acquire_migration_mutex():
        try:
            # Step 2: Re-run pre-flight checks inside the maintenance lock
            preflight = test_target_database(target)
            if not preflight.ok:
                raise DbMigrationError(preflight.error or "Target database pre-flight verification failed.")

            source_major = _get_source_pg_major(source_info)
            target_major = (preflight.pg_version_num // 10000) if preflight.pg_version_num else None
            pg_dump_bin, pg_restore_bin, tool_err = select_pg_migration_tools(
                source_major,
                target_major,
                which_fn=shutil.which,
            )
            if tool_err or not pg_dump_bin or not pg_restore_bin:
                raise DbMigrationError(
                    tool_err or "pg_dump and pg_restore client tools are required in the application container."
                )

            # Step 3: Dump source database to a private temporary file (0600)
            dump_path = _dump_source_database(
                source_info,
                pg_dump_bin=pg_dump_bin,
                other_secrets=(target.password,),
            )

            # Step 4: Restore into target database in a single transaction
            restore_cmd = [
                pg_restore_bin,
                "-h",
                target.host,
                "-p",
                str(target.port),
                "-U",
                target.user,
                "-d",
                target.dbname,
                "--no-owner",
                "--no-acl",
                "--exit-on-error",
                "--single-transaction",
                str(dump_path),
            ]
            _run_pg_tool(
                restore_cmd,
                password=target.password,
                sslmode=target.sslmode,
                tool_name="pg_restore",
                other_secrets=(source_info.password,),
            )

            # Step 5: Verify alembic_version and core table row counts
            alembic_rev, verified_counts = _verify_source_and_target_integrity(
                source_info=source_info,
                target=target,
            )

            # Step 6: Atomic cutover & live query check
            new_generation = _commit_cutover_and_verify(
                target,
                source_info=source_info,
                previous_runtime_cfg=previous_runtime_cfg,
                revert_to_env=False,
            )

            return MigrationResult(
                ok=True,
                message=(
                    f"Database migrated and switched to {target.host}:{target.port}/{target.dbname} "
                    f"(generation {new_generation})."
                ),
                generation=new_generation,
                host=target.host,
                port=target.port,
                dbname=target.dbname,
                user=target.user,
                sslmode=target.sslmode,
                alembic_version=alembic_rev,
                verified_tables=verified_counts,
            )
        except DbMigrationError:
            raise
        except Exception as exc:
            raise DbMigrationError(
                sanitize_db_error(exc, target.password, source_info.password)
            ) from exc
        finally:
            _cleanup_paths(dump_path)


def get_local_rollback_status() -> Dict[str, Any]:
    """
    Inspect readiness for rolling back from an external database to the local Docker PostgreSQL container.
    Never exposes any database password.
    """
    active_info = get_effective_db_info(include_secrets=False)
    env_info = get_env_db_info(include_secrets=True)

    applicable = bool(active_info.mode == "external")
    has_env_local = bool(env_info.mode == "local" and (env_info.password or "").strip())

    host = env_info.host if env_info.mode == "local" else "db"
    port = int(env_info.port if env_info.mode == "local" else 5432)
    dbname = env_info.dbname or "valhalla_db"
    user = env_info.user or "postgres"
    sslmode = env_info.sslmode if env_info.mode == "local" else "disable"

    status: Dict[str, Any] = {
        "applicable": applicable,
        "can_use_env_credentials": has_env_local,
        "host": host,
        "port": port,
        "dbname": dbname,
        "user": user,
        "sslmode": sslmode,
        "reachable": False,
        "pg_version": None,
        "error": None,
    }
    if not applicable or not has_env_local:
        return status

    conn = None
    try:
        conn = _connect_pg(
            host=host,
            port=port,
            dbname=dbname,
            user=user,
            password=env_info.password or "",
            sslmode=sslmode,
            timeout=2,
        )
        with conn.cursor() as cur:
            cur.execute("SELECT version()")
            row = cur.fetchone()
            full_ver = str(row[0] or "") if row else ""
            status["reachable"] = True
            status["pg_version"] = " ".join(full_ver.split()[:2]) if full_ver else "PostgreSQL"
    except Exception as exc:
        status["error"] = sanitize_db_error(exc, env_info.password)
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
    return status


def create_active_db_snapshot() -> Tuple[Path, str]:
    """
    Create a temporary custom-format pg_dump snapshot of the currently active PostgreSQL database
    for browser download. Caller is responsible for deleting the returned temporary file path.
    """
    source_info = get_effective_db_info(include_secrets=True)
    if not source_info.url or not source_info.url.startswith("postgresql"):
        raise DbMigrationError("Database snapshot export is only supported when running on PostgreSQL.")

    source_major = _get_source_pg_major(source_info)
    if source_major is None:
        raise DbMigrationError("Unable to detect source PostgreSQL version before selecting pg_dump.")
    pg_dump_bin, _, tool_err = select_pg_tool_for_server(
        "pg_dump",
        source_major,
        which_fn=shutil.which,
    )
    if tool_err or not pg_dump_bin:
        raise DbMigrationError(tool_err or "pg_dump client tool is required in the application container.")

    dump_path = _dump_source_database(source_info, pg_dump_bin=pg_dump_bin)
    safe_db = re.sub(r"[^A-Za-z0-9_.-]+", "_", source_info.dbname or "valhalla_db")
    ts = now_utc().strftime("%Y%m%dT%H%M%SZ")
    return dump_path, f"valhalla_{safe_db}_{ts}.dump"


def rollback_to_local_database(override_target: Optional[TargetDbConfig] = None) -> MigrationResult:
    """
    Safely dump all live data from the active external PostgreSQL database, insert/restore it
    into the local Docker PostgreSQL database (replacing stale tables cleanly inside a transaction),
    verify schema version + core table counts, and switch the running application back to local DB.
    """
    source_info = get_effective_db_info(include_secrets=True)
    if not source_info.url or not source_info.url.startswith("postgresql"):
        raise DbMigrationError("Live database rollback is only supported when running on PostgreSQL.")
    if source_info.mode == "local":
        raise DbMigrationValidationError("Application is already running on a local database.")

    env_info = get_env_db_info(include_secrets=True)
    using_env_local = override_target is None
    if override_target is not None:
        target = override_target
        if target.host.lower() not in {"db", "localhost", "127.0.0.1", "::1"}:
            raise DbMigrationValidationError("Local rollback target host must be a local database host ('db' or 'localhost').")
    else:
        if env_info.mode != "local" or not (env_info.password or "").strip():
            raise DbMigrationValidationError(
                "Local database credentials were not found in .env; please enter target local database details."
            )
        target = validate_target_db_config(
            host=env_info.host,
            port=env_info.port,
            dbname=env_info.dbname,
            user=env_info.user,
            password=env_info.password or "",
            sslmode=env_info.sslmode,
        )

    if not shutil.which("pg_dump") or not shutil.which("pg_restore"):
        raise DbMigrationError("pg_dump and pg_restore client tools are required in the application container.")

    previous_runtime_cfg = load_runtime_db_config()
    dump_path: Optional[Path] = None
    raw_sql_path: Optional[Path] = None
    clean_sql_path: Optional[Path] = None

    with _acquire_migration_mutex():
        try:
            # Verify local container reachability, PG version >= 15, and CREATE privileges
            preflight = _run_preflight_checks(target, require_empty=False, check_client_tool=False)
            if not preflight.ok:
                detail = preflight.error or "Local database container is unreachable."
                raise DbMigrationError(
                    f"Local PostgreSQL container check failed: {detail} "
                    "(Start the local container with './scripts/manage.sh start-local-db' if stopped.)"
                )

            source_major = _get_source_pg_major(source_info)
            if source_major is None:
                raise DbMigrationError("Unable to detect source PostgreSQL version before selecting pg_dump.")
            target_major = (preflight.pg_version_num // 10000) if preflight.pg_version_num else None

            is_downgrade = target_major is not None and source_major > target_major
            pg_dump_bin, _, dump_err = select_pg_tool_for_server(
                "pg_dump",
                source_major,
                which_fn=shutil.which,
            )
            if dump_err or not pg_dump_bin:
                raise DbMigrationError(dump_err or "pg_dump client tool is required in the application container.")

            dump_path = _dump_source_database(
                source_info,
                pg_dump_bin=pg_dump_bin,
                other_secrets=(target.password,),
            )

            if is_downgrade:
                # External PG 17-19 -> Local PG 16: extract SQL with source-matched pg_restore,
                # strip PG 17+ `SET transaction_timeout`, and apply atomically with psql.
                restore_sql_bin, _, r_err = select_pg_tool_for_server(
                    "pg_restore",
                    source_major,
                    which_fn=shutil.which,
                )
                psql_bin, _, p_err = select_pg_tool_for_server(
                    "psql",
                    source_major,
                    which_fn=shutil.which,
                )
                if r_err or not restore_sql_bin or p_err or not psql_bin:
                    raise DbMigrationError(
                        r_err or p_err or "pg_restore and psql client tools are required for local rollback."
                    )

                raw_sql_path = _create_private_temp_file("valhalla_db_raw_", ".sql")
                clean_sql_path = _create_private_temp_file("valhalla_db_clean_", ".sql")
                _run_pg_tool(
                    [
                        restore_sql_bin,
                        "--clean",
                        "--if-exists",
                        "--no-owner",
                        "--no-acl",
                        "-f",
                        str(raw_sql_path),
                        str(dump_path),
                    ],
                    password="",
                    sslmode="",
                    tool_name="pg_restore",
                    other_secrets=(source_info.password, target.password),
                )
                _prepare_downgrade_sql(raw_sql_path, clean_sql_path)

                _run_pg_tool(
                    [
                        psql_bin,
                        "-h",
                        target.host,
                        "-p",
                        str(target.port),
                        "-U",
                        target.user,
                        "-d",
                        target.dbname,
                        "-X",
                        "--single-transaction",
                        "-v",
                        "ON_ERROR_STOP=1",
                        "-f",
                        str(clean_sql_path),
                    ],
                    password=target.password,
                    sslmode=target.sslmode,
                    tool_name="psql",
                    other_secrets=(source_info.password,),
                )
            else:
                pg_restore_bin, _, r_err = select_pg_tool_for_server(
                    "pg_restore",
                    target_major,
                    which_fn=shutil.which,
                )
                if r_err or not pg_restore_bin:
                    raise DbMigrationError(r_err or "pg_restore client tool is required in the application container.")

                _run_pg_tool(
                    [
                        pg_restore_bin,
                        "-h",
                        target.host,
                        "-p",
                        str(target.port),
                        "-U",
                        target.user,
                        "-d",
                        target.dbname,
                        "--clean",
                        "--if-exists",
                        "--no-owner",
                        "--no-acl",
                        "--exit-on-error",
                        "--single-transaction",
                        str(dump_path),
                    ],
                    password=target.password,
                    sslmode=target.sslmode,
                    tool_name="pg_restore",
                    other_secrets=(source_info.password,),
                )

            alembic_rev, verified_counts = _verify_source_and_target_integrity(
                source_info=source_info,
                target=target,
            )

            revert_to_env = bool(
                (using_env_local or (
                    env_info.mode == "local"
                    and target.host == env_info.host
                    and int(target.port) == int(env_info.port)
                    and target.dbname == env_info.dbname
                    and target.user == env_info.user
                    and target.password == (env_info.password or "")
                ))
            )
            new_generation = _commit_cutover_and_verify(
                target,
                source_info=source_info,
                previous_runtime_cfg=previous_runtime_cfg,
                revert_to_env=revert_to_env,
            )

            return MigrationResult(
                ok=True,
                message=(
                    f"Rolled back and switched to local database {target.host}:{target.port}/{target.dbname} "
                    f"(generation {new_generation})."
                ),
                generation=new_generation,
                host=target.host,
                port=target.port,
                dbname=target.dbname,
                user=target.user,
                sslmode=target.sslmode,
                alembic_version=alembic_rev,
                verified_tables=verified_counts,
            )
        except DbMigrationError:
            raise
        except Exception as exc:
            raise DbMigrationError(
                sanitize_db_error(exc, target.password, source_info.password)
            ) from exc
        finally:
            _cleanup_paths(dump_path, raw_sql_path, clean_sql_path)
