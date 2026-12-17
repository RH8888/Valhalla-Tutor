"""Restore a custom-format PostgreSQL dump safely via a staged replacement database."""

from __future__ import annotations

import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import uuid
from typing import Iterable, Optional, Set

import psycopg2
from psycopg2 import errors as pg_errors
from psycopg2 import sql

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.core.db_runtime import get_effective_db_info, select_pg_tool_for_server
from app.services.db_migration_service import sanitize_db_error

_PG_TABLE_LIST_RE = re.compile(r"^\d+;\s+\d+\s+\d+\s+TABLE\s+public\s+(\S+)\s+")


def _connect_maintenance_db(
    *,
    host: str,
    port: int,
    user: str,
    password: str,
    sslmode: str,
    target_dbname: str,
):
    candidates = [db for db in ("postgres", "template1") if db != target_dbname]
    last_exc: Optional[Exception] = None
    for maint_db in candidates:
        try:
            conn = psycopg2.connect(
                host=host,
                port=int(port),
                user=user,
                password=password,
                dbname=maint_db,
                sslmode=sslmode,
                connect_timeout=5,
            )
            conn.autocommit = True
            return conn
        except Exception as exc:
            last_exc = exc
    assert last_exc is not None
    raise last_exc


def extract_expected_public_tables(pg_restore_bin: str, dump_path: Path) -> Set[str]:
    """List public base tables present in the custom-format pg_dump archive."""
    proc = subprocess.run(
        [pg_restore_bin, "--list", str(dump_path)],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        return set()
    tables: Set[str] = set()
    for line in proc.stdout.splitlines():
        m = _PG_TABLE_LIST_RE.match(line.strip())
        if m:
            tbl = m.group(1).strip().strip('"')
            if tbl:
                tables.add(tbl)
    return tables


def _verify_restored_database(
    *,
    host: str,
    port: int,
    user: str,
    password: str,
    dbname: str,
    sslmode: str,
    expected_tables: Iterable[str],
) -> None:
    expected = {t for t in expected_tables if t}
    with psycopg2.connect(
        host=host,
        port=int(port),
        user=user,
        password=password,
        dbname=dbname,
        sslmode=sslmode,
        connect_timeout=5,
    ) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT 1")
            if expected:
                cur.execute(
                    "SELECT table_name FROM information_schema.tables "
                    "WHERE table_schema = 'public' AND table_type = 'BASE TABLE'"
                )
                present = {str(row[0]) for row in cur.fetchall() if row and row[0]}
                missing = sorted(expected - present)
                if missing:
                    raise RuntimeError(
                        f"Restored database missing expected table(s): {', '.join(missing[:8])}"
                    )


def _drop_database_best_effort(conn, dbname: str) -> None:
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                "WHERE datname = %s AND pid <> pg_backend_pid()",
                (dbname,),
            )
            cur.execute(sql.SQL("DROP DATABASE IF EXISTS {}").format(sql.Identifier(dbname)))
    except Exception:
        pass


def _terminate_db_sessions(conn, dbname: str) -> None:
    with conn.cursor() as cur:
        cur.execute(
            "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
            "WHERE datname = %s AND pid <> pg_backend_pid()",
            (dbname,),
        )


def _restore_via_stage_and_swap(
    *,
    info,
    pg_restore_bin: str,
    dump_path: Path,
    expected_tables: Set[str],
    env: dict[str, str],
) -> None:
    maint_conn = _connect_maintenance_db(
        host=info.host,
        port=int(info.port),
        user=info.user,
        password=info.password or "",
        sslmode=info.sslmode,
        target_dbname=info.dbname,
    )
    suffix = uuid.uuid4().hex[:10]
    stage_db = f"valhalla_restore_stage_{suffix}"
    backup_db = f"valhalla_pre_restore_{suffix}"
    created_stage = False

    try:
        with maint_conn.cursor() as cur:
            try:
                cur.execute(
                    sql.SQL("CREATE DATABASE {} TEMPLATE template0").format(
                        sql.Identifier(stage_db)
                    )
                )
            except pg_errors.InsufficientPrivilege:
                raise
            except psycopg2.Error:
                cur.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(stage_db)))
            created_stage = True

        proc = subprocess.run(
            [
                pg_restore_bin,
                "-h",
                info.host,
                "-p",
                str(info.port),
                "-U",
                info.user,
                "-d",
                stage_db,
                "--no-owner",
                "--no-privileges",
                "--single-transaction",
                "--exit-on-error",
                str(dump_path),
            ],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode != 0:
            raw_err = (proc.stderr or proc.stdout or f"pg_restore exited with code {proc.returncode}").strip()
            raise RuntimeError(sanitize_db_error(raw_err, info.password))

        _verify_restored_database(
            host=info.host,
            port=int(info.port),
            user=info.user,
            password=info.password or "",
            dbname=stage_db,
            sslmode=info.sslmode,
            expected_tables=expected_tables,
        )

        # Controlled cutover: keep original DB until renamed replacement is verified.
        renamed_old = False
        renamed_new = False
        with maint_conn.cursor() as cur:
            _terminate_db_sessions(maint_conn, stage_db)
            _terminate_db_sessions(maint_conn, info.dbname)
            try:
                cur.execute(
                    sql.SQL("ALTER DATABASE {} RENAME TO {}").format(
                        sql.Identifier(info.dbname),
                        sql.Identifier(backup_db),
                    )
                )
                renamed_old = True
                cur.execute(
                    sql.SQL("ALTER DATABASE {} RENAME TO {}").format(
                        sql.Identifier(stage_db),
                        sql.Identifier(info.dbname),
                    )
                )
                renamed_new = True
                created_stage = False
            except Exception:
                if renamed_old and not renamed_new:
                    _terminate_db_sessions(maint_conn, info.dbname)
                    _terminate_db_sessions(maint_conn, backup_db)
                    cur.execute(
                        sql.SQL("ALTER DATABASE {} RENAME TO {}").format(
                            sql.Identifier(backup_db),
                            sql.Identifier(info.dbname),
                        )
                    )
                raise

        try:
            _verify_restored_database(
                host=info.host,
                port=int(info.port),
                user=info.user,
                password=info.password or "",
                dbname=info.dbname,
                sslmode=info.sslmode,
                expected_tables=expected_tables,
            )
        except Exception:
            try:
                _terminate_db_sessions(maint_conn, info.dbname)
                _terminate_db_sessions(maint_conn, backup_db)
                with maint_conn.cursor() as cur:
                    cur.execute(
                        sql.SQL("ALTER DATABASE {} RENAME TO {}").format(
                            sql.Identifier(info.dbname),
                            sql.Identifier(stage_db),
                        )
                    )
                    created_stage = True
                    cur.execute(
                        sql.SQL("ALTER DATABASE {} RENAME TO {}").format(
                            sql.Identifier(backup_db),
                            sql.Identifier(info.dbname),
                        )
                    )
            except Exception:
                pass
            raise

        _drop_database_best_effort(maint_conn, backup_db)
    finally:
        if created_stage:
            _drop_database_best_effort(maint_conn, stage_db)
        try:
            maint_conn.close()
        except Exception:
            pass


def _restore_via_single_tx_psql_fallback(
    *,
    info,
    pg_restore_bin: str,
    server_major: int,
    dump_path: Path,
    expected_tables: Set[str],
    env: dict[str, str],
) -> None:
    psql_bin, _, psql_err = select_pg_tool_for_server("psql", server_major)
    if psql_err or not psql_bin:
        psql_bin = shutil.which("psql")
    if not psql_bin:
        raise RuntimeError(psql_err or "psql client tool is required for fallback restoration.")

    sql_fd, sql_tmp = tempfile.mkstemp(prefix="valhalla_restore_sql_", suffix=".sql")
    os.close(sql_fd)
    sql_path = Path(sql_tmp)
    try:
        try:
            os.chmod(sql_path, 0o600)
        except OSError:
            pass

        with open(sql_path, "w", encoding="utf-8") as out_f:
            out_f.write("DROP SCHEMA IF EXISTS public CASCADE;\nCREATE SCHEMA public;\n")
            out_f.flush()
            dump_proc = subprocess.run(
                [
                    pg_restore_bin,
                    "--no-owner",
                    "--no-privileges",
                    "--file=-",
                    str(dump_path),
                ],
                stdout=out_f,
                stderr=subprocess.PIPE,
                env=env,
                check=False,
            )
            if dump_proc.returncode != 0:
                err_txt = (dump_proc.stderr or b"").decode("utf-8", errors="replace").strip()
                raise RuntimeError(sanitize_db_error(err_txt or f"pg_restore --file=- exited {dump_proc.returncode}", info.password))

        with open(sql_path, "r", encoding="utf-8") as in_f:
            psql_proc = subprocess.run(
                [
                    psql_bin,
                    "-h",
                    info.host,
                    "-p",
                    str(info.port),
                    "-U",
                    info.user,
                    "-d",
                    info.dbname,
                    "-X",
                    "-v",
                    "ON_ERROR_STOP=1",
                    "--single-transaction",
                ],
                stdin=in_f,
                capture_output=True,
                text=True,
                env=env,
                check=False,
            )
        if psql_proc.returncode != 0:
            raw_err = (psql_proc.stderr or psql_proc.stdout or f"psql exited with code {psql_proc.returncode}").strip()
            raise RuntimeError(sanitize_db_error(raw_err, info.password))

        _verify_restored_database(
            host=info.host,
            port=int(info.port),
            user=info.user,
            password=info.password or "",
            dbname=info.dbname,
            sslmode=info.sslmode,
            expected_tables=expected_tables,
        )
    finally:
        if sql_path.exists():
            try:
                sql_path.unlink()
            except OSError:
                pass


def restore_database_from_stream(stdin_buffer=None) -> None:
    stream = stdin_buffer or sys.stdin.buffer
    info = get_effective_db_info(include_secrets=True)

    with psycopg2.connect(
        host=info.host,
        port=int(info.port),
        user=info.user,
        password=info.password or "",
        dbname=info.dbname,
        sslmode=info.sslmode,
        connect_timeout=5,
    ) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT current_setting('server_version_num')::int")
            ver_num = int(cur.fetchone()[0])

    server_major = ver_num // 10000
    pg_restore_bin, _, err = select_pg_tool_for_server("pg_restore", server_major)
    if err or not pg_restore_bin:
        raise RuntimeError(err or "pg_restore not found")

    dump_fd, dump_tmp = tempfile.mkstemp(prefix="valhalla_restore_dump_", suffix=".dump")
    dump_path = Path(dump_tmp)
    try:
        try:
            os.chmod(dump_path, 0o600)
        except OSError:
            pass
        with os.fdopen(dump_fd, "wb") as f:
            shutil.copyfileobj(stream, f)
        if not dump_path.exists() or dump_path.stat().st_size == 0:
            raise RuntimeError("Database dump stream is empty.")

        expected_tables = extract_expected_public_tables(pg_restore_bin, dump_path)
        env = {**os.environ, "PGPASSWORD": info.password or "", "PGSSLMODE": info.sslmode}
        try:
            _restore_via_stage_and_swap(
                info=info,
                pg_restore_bin=pg_restore_bin,
                dump_path=dump_path,
                expected_tables=expected_tables,
                env=env,
            )
        except pg_errors.InsufficientPrivilege:
            _restore_via_single_tx_psql_fallback(
                info=info,
                pg_restore_bin=pg_restore_bin,
                server_major=server_major,
                dump_path=dump_path,
                expected_tables=expected_tables,
                env=env,
            )
    finally:
        if dump_path.exists():
            try:
                dump_path.unlink()
            except OSError:
                pass


def main() -> int:
    try:
        restore_database_from_stream()
        return 0
    except Exception as exc:
        info_pw: Optional[str] = None
        try:
            info_pw = get_effective_db_info(include_secrets=True).password
        except Exception:
            pass
        safe = sanitize_db_error(str(exc), info_pw)
        print(f"PostgreSQL restore failed: {safe}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
