from pathlib import Path
import subprocess
import sys

import pytest
from fastapi.testclient import TestClient

from app import cli
from app.core import database, db_runtime
from app.core.config import settings
from app.core.dependencies import SESSION_COOKIE_NAME
from app.core.i18n import LOCALE_COOKIE_NAME, translate
from app.services import db_migration_service as mig
from app.services import telegram_backup_service


class _FakeCursor:
    def __init__(self, *, version_num=160004, version_str="PostgreSQL 16.4", create_priv=True, table_count=0):
        self.version_num = version_num
        self.version_str = version_str
        self.create_priv = create_priv
        self.table_count = table_count
        self._last = None

    def execute(self, sql, params=None):
        s = sql.strip()
        if s == "SELECT 1":
            self._last = (1,)
        elif "server_version_num" in s:
            self._last = (self.version_str, self.version_num)
        elif "has_schema_privilege" in s:
            self._last = (self.create_priv,)
        elif "information_schema.tables" in s and "COUNT(*)" in s:
            self._last = (self.table_count,)
        else:
            self._last = (1,)

    def fetchone(self):
        return self._last

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False


class _FakeConn:
    def __init__(self, cursor_obj):
        self._cursor = cursor_obj
        self.autocommit = False

    def cursor(self):
        return self._cursor

    def close(self):
        pass

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False


def test_runtime_db_config_encryption_roundtrip_and_redaction(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(settings, "DATA_DIR", str(tmp_path))
    monkeypatch.setattr(settings, "SECRET_KEY", "unit-test-secret-key-at-least-32-chars-long")
    monkeypatch.setattr(settings, "DATABASE_URL", "postgresql+psycopg2://envu:envp@db:5432/valhalla_db")
    db_runtime._stat_cache = None

    secret_pw = "p@ss:w#rd%123$!?"
    saved = db_runtime.save_runtime_db_config(
        host="db.remote.internal",
        port=5433,
        dbname="valhalla_prod",
        user="valhalla_app",
        password=secret_pw,
        sslmode="verify-full",
    )
    assert saved.generation == 1
    assert saved.sslmode == "verify-full"

    enc_path = db_runtime.get_runtime_config_path()
    assert enc_path.exists()
    raw_blob = enc_path.read_text(encoding="utf-8")
    assert secret_pw not in raw_blob
    assert "db.remote.internal" not in raw_blob

    info = db_runtime.get_effective_db_info(include_secrets=False)
    assert info.source == "runtime_override"
    assert info.mode == "external"
    assert info.host == "db.remote.internal"
    assert info.port == 5433
    assert info.dbname == "valhalla_prod"
    assert info.user == "valhalla_app"
    assert info.sslmode == "verify-full"
    assert info.generation == 1
    assert info.password is None
    assert info.url is None

    eff_url = db_runtime.get_effective_database_url()
    assert "sslmode=verify-full" in eff_url
    assert "%24" in eff_url or "%25" in eff_url
    info_secret = db_runtime.get_effective_db_info(include_secrets=True)
    assert info_secret.password == secret_pw

    # Generation increments on subsequent save
    saved2 = db_runtime.save_runtime_db_config(
        host="db",
        port=5432,
        dbname="valhalla_db",
        user="postgres",
        password="another_pw_value",
        sslmode="disable",
    )
    assert saved2.generation == 2
    assert db_runtime.get_effective_db_info(include_secrets=False).mode == "local"

    # Reset reverts back to .env config
    removed_cfg, removed_lock = db_runtime.reset_runtime_db_config()
    assert removed_cfg is True
    assert removed_lock is False
    reverted = db_runtime.get_effective_db_info(include_secrets=False)
    assert reverted.source == "env"
    assert reverted.host == "db"
    assert reverted.generation == 0


def test_multi_worker_hot_swap_generation_reload(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(settings, "DATA_DIR", str(tmp_path))
    monkeypatch.setattr(settings, "SECRET_KEY", "unit-test-secret-key-at-least-32-chars-long")
    db_runtime._stat_cache = None

    disposed_engines = []
    built_urls = []

    class _DummyEngine:
        def __init__(self, url: str):
            self.url = url

        def dispose(self):
            disposed_engines.append(self.url)

    def _fake_build_engine(url: str):
        built_urls.append(url)
        return _DummyEngine(url)

    orig_engine = database.engine
    orig_sessionlocal = database.SessionLocal
    orig_gen = database._loaded_generation

    try:
        initial_engine = _DummyEngine("sqlite:///initial.db")
        monkeypatch.setattr(database, "create_engine_for_url", _fake_build_engine)
        monkeypatch.setattr(database, "engine", initial_engine)
        monkeypatch.setattr(database, "_loaded_generation", 0)

        # Gen matches -> no reload, returns existing engine
        assert database.ensure_current_engine() is initial_engine
        assert len(disposed_engines) == 0

        # Worker writes generation 1
        db_runtime.save_runtime_db_config(
            host="new-pg.internal",
            port=5432,
            dbname="valhalla_new",
            user="appuser",
            password="pw_new_secret",
            sslmode="require",
        )

        # Peer worker detects generation mismatch -> disposes old engine and binds new one
        new_engine = database.ensure_current_engine()
        assert new_engine is not initial_engine
        assert disposed_engines == ["sqlite:///initial.db"]
        assert database.get_loaded_generation() == 1
        assert "new-pg.internal" in built_urls[-1]

        # Subsequent calls in same worker do not reload again until generation changes
        assert database.ensure_current_engine() is new_engine
        assert len(built_urls) == 1
    finally:
        database.engine = orig_engine
        database.SessionLocal = orig_sessionlocal
        database.SessionLocal.configure(bind=orig_engine)
        database._loaded_generation = orig_gen
        db_runtime._stat_cache = None


def test_cli_show_db_config_and_reset_db_config(tmp_path: Path, monkeypatch, capsys):
    monkeypatch.setattr(settings, "DATA_DIR", str(tmp_path))
    monkeypatch.setattr(settings, "SECRET_KEY", "unit-test-secret-key-at-least-32-chars-long")
    db_runtime._stat_cache = None

    secret_pw = "TOP_SECRET_NEVER_PRINT_999"
    db_runtime.save_runtime_db_config(
        host="remote-pg.internal",
        port=5432,
        dbname="valhalla_ext",
        user="ext_user",
        password=secret_pw,
        sslmode="require",
    )
    db_runtime.write_migration_lock()

    monkeypatch.setattr(sys, "argv", ["cli", "show-db-config"])
    cli.main()
    out = capsys.readouterr().out
    assert "source=runtime_override" in out
    assert "mode=external" in out
    assert "host=remote-pg.internal" in out
    assert "migration_lock=True" in out
    assert secret_pw not in out

    monkeypatch.setattr(sys, "argv", ["cli", "reset-db-config"])
    cli.main()
    out_reset = capsys.readouterr().out
    assert "removed_override=True" in out_reset
    assert "removed_lock=True" in out_reset
    assert not db_runtime.get_runtime_config_path().exists()
    assert not db_runtime.is_migration_in_progress()


def test_target_validation_rejects_injection_and_same_target(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(settings, "DATA_DIR", str(tmp_path))
    monkeypatch.setattr(settings, "DATABASE_URL", "postgresql+psycopg2://postgres:pw@db:5432/valhalla_db")
    db_runtime._stat_cache = None

    with pytest.raises(mig.DbMigrationValidationError):
        mig.validate_target_db_config(
            host="-oProxyCommand=id", port="5432", dbname="tdb", user="u", password="p", sslmode="require"
        )
    with pytest.raises(mig.DbMigrationValidationError):
        mig.validate_target_db_config(
            host="pg.example.com bad", port="5432", dbname="tdb", user="u", password="p", sslmode="require"
        )
    with pytest.raises(mig.DbMigrationValidationError):
        mig.validate_target_db_config(
            host="pg.example.com", port="70000", dbname="tdb", user="u", password="p", sslmode="require"
        )
    with pytest.raises(mig.DbMigrationValidationError):
        mig.validate_target_db_config(
            host="pg.example.com", port="5432", dbname="tdb", user="-Uadmin", password="p", sslmode="require"
        )
    with pytest.raises(mig.DbMigrationValidationError):
        mig.validate_target_db_config(
            host="pg.example.com", port="5432", dbname="tdb", user="u", password="p", sslmode="bogus"
        )
    with pytest.raises(mig.DbMigrationValidationError):
        mig.validate_target_db_config(
            host="pg.example.com", port="5432", dbname="tdb", user="u", password="", sslmode="require"
        )
    with pytest.raises(mig.DbMigrationValidationError, match="different"):
        mig.validate_target_db_config(
            host="db", port="5432", dbname="valhalla_db", user="postgres", password="pw2", sslmode="prefer"
        )

    valid = mig.validate_target_db_config(
        host="db2.example.com", port="5432", dbname="valhalla_db", user="u", password="pw2", sslmode="require"
    )
    assert valid.host == "db2.example.com"
    assert valid.port == 5432

    redacted = mig.sanitize_db_error(
        "Failed PGPASSWORD=my$pw connect postgresql+psycopg2://u:my$pw@host/db with raw my$pw",
        "my$pw",
    )
    assert "my$pw" not in redacted
    assert "[REDACTED]" in redacted


def test_preflight_checks_version_privileges_and_non_empty_target(monkeypatch):
    target = mig.TargetDbConfig(
        host="pg2.example.com", port=5432, dbname="valhalla_new", user="u", password="secret_target_pw", sslmode="require"
    )

    monkeypatch.setattr(
        mig,
        "_connect_pg",
        lambda **kw: _FakeConn(_FakeCursor(version_num=160004, version_str="PostgreSQL 16.4", create_priv=True, table_count=0)),
    )
    res_ok = mig.test_target_database(target)
    assert res_ok.ok is True
    assert len(res_ok.checks) == 4
    assert all(c.passed for c in res_ok.checks)

    monkeypatch.setattr(
        mig,
        "_connect_pg",
        lambda **kw: _FakeConn(_FakeCursor(version_num=140011, version_str="PostgreSQL 14.11", create_priv=True, table_count=0)),
    )
    res_old = mig.test_target_database(target)
    assert res_old.ok is False
    assert any(c.key == "version" and not c.passed for c in res_old.checks)

    monkeypatch.setattr(
        mig,
        "_connect_pg",
        lambda **kw: _FakeConn(_FakeCursor(version_num=160004, version_str="PostgreSQL 16.4", create_priv=False, table_count=0)),
    )
    res_priv = mig.test_target_database(target)
    assert res_priv.ok is False
    assert any(c.key == "privileges" and not c.passed for c in res_priv.checks)

    monkeypatch.setattr(
        mig,
        "_connect_pg",
        lambda **kw: _FakeConn(_FakeCursor(version_num=160004, version_str="PostgreSQL 16.4", create_priv=True, table_count=4)),
    )
    res_non_empty = mig.test_target_database(target)
    assert res_non_empty.ok is False
    assert any(c.key == "empty_target" and not c.passed and "4 table(s)" in c.detail for c in res_non_empty.checks)


def test_migrate_to_target_database_success_and_failure_rollback(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(settings, "DATA_DIR", str(tmp_path))
    monkeypatch.setattr(settings, "SECRET_KEY", "unit-test-secret-key-at-least-32-chars-long")
    monkeypatch.setattr(settings, "DATABASE_URL", "postgresql+psycopg2://srcu:src_pw_123@db:5432/valhalla_db")
    db_runtime._stat_cache = None

    target = mig.TargetDbConfig(
        host="target-pg.internal",
        port=5432,
        dbname="valhalla_prod",
        user="tgtu",
        password="tgt_SECRET_pw!99",
        sslmode="verify-full",
    )

    monkeypatch.setattr(mig.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(mig, "_get_source_pg_major", lambda info: 16)
    monkeypatch.setattr(
        mig,
        "test_target_database",
        lambda t: mig.PreflightResult(
            ok=True,
            pg_version="PostgreSQL 16.4",
            pg_version_num=160004,
            table_count=0,
            checks=[],
        ),
    )

    recorded_cmds = []
    lock_seen_during_transfer = []
    created_dump_paths = []

    class _DummyCheckQueryResult:
        def scalar(self):
            return 1

    class _DummySession:
        def execute(self, stmt):
            return _DummyCheckQueryResult()

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

    def _fake_subprocess_run(cmd, env=None, capture_output=False, timeout=None, check=False):
        recorded_cmds.append((list(cmd), dict(env or {})))
        lock_seen_during_transfer.append(db_runtime.is_migration_in_progress())
        # Passwords must never be passed on CLI args
        joined = " ".join(cmd)
        assert "src_pw_123" not in joined
        assert target.password not in joined
        tool_name = Path(cmd[0]).name
        if tool_name == "pg_dump":
            assert env["PGPASSWORD"] == "src_pw_123"
            file_arg = cmd[cmd.index("-f") + 1]
            created_dump_paths.append(Path(file_arg))
            Path(file_arg).write_bytes(b"PGDMP_TEST_BYTES")
        elif tool_name == "pg_restore":
            assert env["PGPASSWORD"] == target.password
            assert env["PGSSLMODE"] == "verify-full"
        return subprocess.CompletedProcess(cmd, 0, stdout=b"", stderr=b"")

    monkeypatch.setattr(mig.subprocess, "run", _fake_subprocess_run)
    monkeypatch.setattr(mig, "_verify_source_and_target_integrity", lambda **kw: ("abc123head", {"users": 1}))
    monkeypatch.setattr(mig, "reload_database_engine", lambda force=False: 1)
    monkeypatch.setattr(mig, "check_db_connectivity", lambda: (True, None))
    monkeypatch.setattr(database, "SessionLocal", lambda: _DummySession())

    result = mig.migrate_to_target_database(target)
    assert result.generation == 1
    assert result.alembic_version == "abc123head"
    assert all(lock_seen_during_transfer)
    assert not db_runtime.is_migration_in_progress()
    assert not created_dump_paths[0].exists()
    saved_cfg = db_runtime.load_runtime_db_config()
    assert saved_cfg is not None
    assert saved_cfg.host == "target-pg.internal"

    # Rollback test: failure on restore must NOT write db_runtime.enc and must clean lock & temp file
    db_runtime.reset_runtime_db_config()
    db_runtime._stat_cache = None
    created_dump_paths.clear()

    def _failing_subprocess_run(cmd, env=None, capture_output=False, timeout=None, check=False):
        if Path(cmd[0]).name == "pg_dump":
            file_arg = cmd[cmd.index("-f") + 1]
            created_dump_paths.append(Path(file_arg))
            Path(file_arg).write_bytes(b"PGDMP_TEST_BYTES")
            return subprocess.CompletedProcess(cmd, 0, stdout=b"", stderr=b"")
        err_bytes = f"fatal error authenticating with password {target.password}".encode("utf-8")
        if check:
            raise subprocess.CalledProcessError(1, cmd, output=b"", stderr=err_bytes)
        return subprocess.CompletedProcess(cmd, 1, stdout=b"", stderr=err_bytes)

    monkeypatch.setattr(mig.subprocess, "run", _failing_subprocess_run)
    with pytest.raises(mig.DbMigrationError) as exc_info:
        mig.migrate_to_target_database(target)

    assert target.password not in str(exc_info.value)
    assert "[REDACTED]" in str(exc_info.value)
    assert db_runtime.load_runtime_db_config() is None
    assert not db_runtime.is_migration_in_progress()
    assert not created_dump_paths[0].exists()


def test_maintenance_middleware_returns_503_and_exempts_health(client: TestClient, tmp_path: Path, monkeypatch):
    monkeypatch.setattr(settings, "DATA_DIR", str(tmp_path))
    db_runtime.write_migration_lock()
    try:
        health_resp = client.get("/health")
        assert health_resp.status_code == 200

        json_resp = client.get(
            "/tutor/settings/database",
            headers={"Accept": "application/json"},
            cookies={LOCALE_COOKIE_NAME: "en"},
        )
        assert json_resp.status_code == 503
        assert json_resp.headers.get("retry-after") == "5"
        assert "Database migration in progress" in json_resp.json()["detail"]

        html_resp = client.get("/tutor/settings/database", headers={"Accept": "text/html"})
        assert html_resp.status_code == 503
        assert html_resp.headers.get("retry-after") == "5"

        fa_resp = client.get(
            "/tutor/settings/database",
            headers={"Accept": "application/json"},
            cookies={LOCALE_COOKIE_NAME: "fa"},
        )
        assert fa_resp.status_code == 503
        assert "انتقال پایگاه‌داده در حال انجام است" in fa_resp.json()["detail"]
    finally:
        db_runtime.clear_migration_lock()

    # Without lock, normal RBAC behavior returns 401 for unauthenticated access
    recovered = client.get("/tutor/settings/database")
    assert recovered.status_code == 401


def test_database_settings_routes_rbac_csrf_and_confirmation(
    client: TestClient,
    tutor_session,
    student_session,
    tmp_path: Path,
    monkeypatch,
):
    monkeypatch.setattr(settings, "DATA_DIR", str(tmp_path))
    db_runtime._stat_cache = None

    assert client.get("/tutor/settings/database").status_code == 401

    s_token, _ = student_session
    assert client.get("/tutor/settings/database", cookies={SESSION_COOKIE_NAME: s_token}).status_code == 403

    t_token, t_rec = tutor_session
    client.cookies.set(LOCALE_COOKIE_NAME, "en")
    monkeypatch.setattr(
        "app.routers.tutor_settings.get_active_database_status",
        lambda: {
            "source": "env",
            "mode": "local",
            "host": "db",
            "port": 5432,
            "dbname": "valhalla_db",
            "user": "postgres",
            "sslmode": "prefer",
            "generation": 0,
            "updated_at": None,
            "healthy": True,
            "pg_version": "PostgreSQL 16.4",
            "size_pretty": "18 MB",
            "error": None,
            "is_postgres": True,
        },
    )

    monkeypatch.setattr(
        "app.routers.tutor_settings.get_local_rollback_status",
        lambda: {
            "applicable": False,
            "can_use_env_credentials": True,
            "host": "db",
            "port": 5432,
            "dbname": "valhalla_db",
            "user": "postgres",
            "sslmode": "prefer",
            "reachable": False,
            "pg_version": None,
            "error": None,
        },
    )
    page = client.get("/tutor/settings/database", cookies={SESSION_COOKIE_NAME: t_token})
    assert page.status_code == 200
    assert "PostgreSQL 16.4" in page.text
    assert "18 MB" in page.text
    assert "detach-local-db" not in page.text
    assert "Roll Back to Local PostgreSQL" not in page.text

    monkeypatch.setattr(
        "app.routers.tutor_settings.get_active_database_status",
        lambda: {
            "source": "runtime_override",
            "mode": "external",
            "host": "ext-pg19.example.com",
            "port": 5432,
            "dbname": "valhalla_ext",
            "user": "valhalla_user",
            "sslmode": "require",
            "generation": 1,
            "updated_at": "2026-12-01T12:00:00",
            "healthy": True,
            "pg_version": "PostgreSQL 19.1",
            "size_pretty": "22 MB",
            "error": None,
            "is_postgres": True,
        },
    )
    monkeypatch.setattr(
        "app.routers.tutor_settings.get_local_rollback_status",
        lambda: {
            "applicable": True,
            "can_use_env_credentials": True,
            "host": "db",
            "port": 5432,
            "dbname": "valhalla_db",
            "user": "postgres",
            "sslmode": "disable",
            "reachable": False,
            "pg_version": None,
            "error": "connection refused",
        },
    )
    page_ext = client.get("/tutor/settings/database", cookies={SESSION_COOKIE_NAME: t_token})
    assert page_ext.status_code == 200
    assert "detach-local-db" in page_ext.text
    assert "PostgreSQL 19.1" in page_ext.text
    assert "Roll Back to Local PostgreSQL" in page_ext.text
    assert "start-local-db" in page_ext.text
    assert "rollback-local" in page_ext.text

    # Snapshot route: CSRF guard & file download + temp cleanup
    no_csrf_snap = client.post("/tutor/settings/database/snapshot", cookies={SESSION_COOKIE_NAME: t_token})
    assert no_csrf_snap.status_code == 403

    snap_file = tmp_path / "test_snap.dump"
    snap_file.write_bytes(b"PGDMP_SNAPSHOT_BYTES")
    monkeypatch.setattr(
        "app.routers.tutor_settings.create_active_db_snapshot",
        lambda: (snap_file, "valhalla_ext_20261201.dump"),
    )
    snap_resp = client.post(
        "/tutor/settings/database/snapshot",
        cookies={SESSION_COOKIE_NAME: t_token},
        data={"csrf_token": t_rec.csrf_token},
    )
    assert snap_resp.status_code == 200
    assert snap_resp.content == b"PGDMP_SNAPSHOT_BYTES"
    assert "valhalla_ext_20261201.dump" in snap_resp.headers.get("content-disposition", "")
    assert not snap_file.exists()

    # Rollback route: CSRF guard, phrase confirmation guard, and success redirect
    no_csrf_rb = client.post("/tutor/settings/database/rollback-local", cookies={SESSION_COOKIE_NAME: t_token})
    assert no_csrf_rb.status_code == 403

    bad_rb = client.post(
        "/tutor/settings/database/rollback-local",
        cookies={SESSION_COOKIE_NAME: t_token},
        data={
            "csrf_token": t_rec.csrf_token,
            "confirm_rollback_maintenance": "1",
            "confirm_rollback_phrase": "NOPE",
        },
    )
    assert bad_rb.status_code == 400
    assert "ROLLBACK" in bad_rb.text

    monkeypatch.setattr(
        "app.routers.tutor_settings.rollback_to_local_database",
        lambda override_target=None: mig.MigrationResult(
            ok=True,
            message="Rolled back and switched to local database db:5432/valhalla_db (generation 0).",
            generation=0,
            host="db",
            port=5432,
            dbname="valhalla_db",
            user="postgres",
            sslmode="disable",
            alembic_version="head123",
            verified_tables={"users": 1},
        ),
    )
    ok_rb = client.post(
        "/tutor/settings/database/rollback-local",
        cookies={SESSION_COOKIE_NAME: t_token},
        data={
            "csrf_token": t_rec.csrf_token,
            "confirm_rollback_maintenance": "1",
            "confirm_rollback_phrase": "ROLLBACK",
        },
        follow_redirects=False,
    )
    assert ok_rb.status_code == 303
    assert "/tutor/settings/database?msg=" in ok_rb.headers["location"]

    # CSRF check
    no_csrf = client.post(
        "/tutor/settings/database/test",
        cookies={SESSION_COOKIE_NAME: t_token},
        data={"host": "pg.internal", "port": "5432", "dbname": "db2", "user": "u", "password": "pw", "sslmode": "require"},
    )
    assert no_csrf.status_code == 403

    submitted_secret = "SecretShouldNeverAppearInHtml987"
    monkeypatch.setattr(
        "app.routers.tutor_settings.validate_target_db_config",
        lambda **kw: mig.TargetDbConfig(
            host=kw["host"], port=int(kw["port"]), dbname=kw["dbname"], user=kw["user"], password=kw["password"], sslmode=kw["sslmode"]
        ),
    )
    monkeypatch.setattr(
        "app.routers.tutor_settings.test_target_database",
        lambda target: mig.PreflightResult(
            ok=True,
            pg_version="PostgreSQL 16.4",
            pg_version_num=160004,
            table_count=0,
            checks=[mig.PreflightCheckItem(key="connectivity", label="Network, Authentication & SSL", passed=True, detail="Connected")],
        ),
    )

    test_resp = client.post(
        "/tutor/settings/database/test",
        cookies={SESSION_COOKIE_NAME: t_token},
        data={
            "csrf_token": t_rec.csrf_token,
            "host": "pg2.internal",
            "port": "5432",
            "dbname": "valhalla_ext",
            "user": "ext_user",
            "password": submitted_secret,
            "sslmode": "require",
        },
    )
    assert test_resp.status_code == 200
    assert submitted_secret not in test_resp.text
    assert "All Checks Passed" in test_resp.text

    # Confirmation guard on migrate
    bad_confirm = client.post(
        "/tutor/settings/database/migrate",
        cookies={SESSION_COOKIE_NAME: t_token},
        data={
            "csrf_token": t_rec.csrf_token,
            "host": "pg2.internal",
            "port": "5432",
            "dbname": "valhalla_ext",
            "user": "ext_user",
            "password": submitted_secret,
            "sslmode": "require",
            "confirm_maintenance": "1",
            "confirm_phrase": "NOPE",
        },
    )
    assert bad_confirm.status_code == 400
    assert "MIGRATE" in bad_confirm.text

    monkeypatch.setattr(
        "app.routers.tutor_settings.migrate_to_target_database",
        lambda target: mig.MigrationResult(
            ok=True,
            message=f"Database migrated and switched to {target.host}:{target.port}/{target.dbname} (generation 1).",
            generation=1,
            host=target.host,
            port=target.port,
            dbname=target.dbname,
            user=target.user,
            sslmode=target.sslmode,
            alembic_version="head123",
            verified_tables={"users": 1},
        ),
    )
    ok_migrate = client.post(
        "/tutor/settings/database/migrate",
        cookies={SESSION_COOKIE_NAME: t_token},
        data={
            "csrf_token": t_rec.csrf_token,
            "host": "pg2.internal",
            "port": "5432",
            "dbname": "valhalla_ext",
            "user": "ext_user",
            "password": submitted_secret,
            "sslmode": "require",
            "confirm_maintenance": "1",
            "confirm_phrase": "MIGRATE",
        },
        follow_redirects=False,
    )
    assert ok_migrate.status_code == 303
    assert "/tutor/settings/database?msg=" in ok_migrate.headers["location"]
    assert submitted_secret not in ok_migrate.headers["location"]


def test_telegram_backup_service_uses_effective_database_url(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(settings, "DATA_DIR", str(tmp_path))
    monkeypatch.setattr(settings, "SECRET_KEY", "unit-test-secret-key-at-least-32-chars-long")
    db_runtime._stat_cache = None

    db_runtime.save_runtime_db_config(
        host="ext-pg.example.com",
        port=5432,
        dbname="valhalla_ext",
        user="ext_user",
        password="ext_pw_#123",
        sslmode="require",
    )
    assert telegram_backup_service._extract_db_password() == "ext_pw_#123"


def test_docker_compose_and_i18n_database_parity():
    compose_text = Path("docker-compose.yml").read_text(encoding="utf-8")
    assert 'profiles: ["local-db"]' in compose_text
    assert "image: postgres:16-alpine" in compose_text
    assert "app_data:/app/data" in compose_text
    assert "depends_on:" not in compose_text

    dockerfile_text = Path("Dockerfile").read_text(encoding="utf-8")
    assert "postgresql-client-16" in dockerfile_text
    assert "postgresql-client-19" in dockerfile_text

    setup_text = Path("scripts/setup.sh").read_text(encoding="utf-8")
    assert "postgres:19-alpine" in setup_text

    manage_text = Path("scripts/manage.sh").read_text(encoding="utf-8")
    assert "detach-local-db" in manage_text
    assert "start-local-db" in manage_text
    assert "rollback-local" in manage_text
    assert "active_db_is_external" in manage_text

    cli_text = Path("app/cli.py").read_text(encoding="utf-8")
    assert "rollback-local" in cli_text

    restore_text = Path("scripts/restore.sh").read_text(encoding="utf-8")
    assert "ACTIVE_DB_MODE" in restore_text

    env_example = Path(".env.example").read_text(encoding="utf-8")
    assert "COMPOSE_PROFILES=local-db" in env_example

    msg_fa = translate("Database migrated and switched to db2.example.com:5432/valhalla_prod (generation 2).", locale="fa")
    assert "db2.example.com:5432/valhalla_prod" in msg_fa
    assert "۲" in msg_fa

    preflight_fa = translate("Target schema 'public' already has 3 table(s). Use an empty database.", locale="fa")
    assert "۳" in preflight_fa

    mismatch_fa = translate(
        "Installed pg_dump client (PostgreSQL 16) is older than PostgreSQL 19. Rebuild container with postgresql-client-19.",
        locale="fa",
    )
    assert "۱۹" in mismatch_fa
    assert "postgresql-client-19" in mismatch_fa

    downgrade_fa = translate(
        "Migrating down from PostgreSQL 19 to PostgreSQL 16 is not supported; target server must be PostgreSQL 19 or newer.",
        locale="fa",
    )
    assert "۱۹" in downgrade_fa
    assert "۱۶" in downgrade_fa


def test_pg_tool_resolution_for_pg16_and_pg19(tmp_path: Path):
    for ver in ("16", "19"):
        bin_dir = tmp_path / ver / "bin"
        bin_dir.mkdir(parents=True)
        for tool in ("pg_dump", "pg_restore"):
            p = bin_dir / tool
            p.write_text("#!/bin/sh\n", encoding="utf-8")

    which_ok = lambda name: f"/usr/bin/{name}"

    # Single-server selection avoids PG 17+ transaction_timeout on PG 16 and uses v19 for PG 19
    dump16, major16, err16 = db_runtime.select_pg_tool_for_server("pg_dump", 16, which_fn=which_ok, pgdg_root=tmp_path)
    assert err16 is None
    assert major16 == 16
    assert str(tmp_path / "16" / "bin" / "pg_dump") == dump16

    dump19, major19, err19 = db_runtime.select_pg_tool_for_server("pg_dump", 19, which_fn=which_ok, pgdg_root=tmp_path)
    assert err19 is None
    assert major19 == 19
    assert str(tmp_path / "19" / "bin" / "pg_dump") == dump19

    # Migration tool selection matrix: 16->16 uses 16, 16->19 & 19->19 use 19, 19->16 is rejected
    d_16_16, r_16_16, e_16_16 = db_runtime.select_pg_migration_tools(16, 16, which_fn=which_ok, pgdg_root=tmp_path)
    assert e_16_16 is None
    assert "16" in d_16_16 and "16" in r_16_16

    d_16_19, r_16_19, e_16_19 = db_runtime.select_pg_migration_tools(16, 19, which_fn=which_ok, pgdg_root=tmp_path)
    assert e_16_19 is None
    assert "19" in d_16_19 and "19" in r_16_19

    d_19_19, r_19_19, e_19_19 = db_runtime.select_pg_migration_tools(19, 19, which_fn=which_ok, pgdg_root=tmp_path)
    assert e_19_19 is None
    assert "19" in d_19_19 and "19" in r_19_19

    _, _, e_19_16 = db_runtime.select_pg_migration_tools(19, 16, which_fn=which_ok, pgdg_root=tmp_path)
    assert e_19_16 is not None
    assert "Migrating down from PostgreSQL 19 to PostgreSQL 16" in e_19_16

    # Missing PG 19 binary reports clear upgrade diagnostic
    only_16_root = tmp_path / "only16"
    (only_16_root / "16" / "bin").mkdir(parents=True)
    for tool in ("pg_dump", "pg_restore"):
        (only_16_root / "16" / "bin" / tool).write_text("#!/bin/sh\n", encoding="utf-8")

    missing_bin, found_major, err_missing = db_runtime.select_pg_tool_for_server(
        "pg_restore", 19, which_fn=which_ok, pgdg_root=only_16_root
    )
    assert missing_bin is None
    assert found_major == 16
    assert "older than PostgreSQL 19" in (err_missing or "")


def test_preflight_and_migration_to_external_postgresql_19(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(settings, "DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setattr(settings, "SECRET_KEY", "unit-test-secret-key-at-least-32-chars-long")
    monkeypatch.setattr(settings, "DATABASE_URL", "postgresql+psycopg2://srcu:src_pw_123@db:5432/valhalla_db")
    db_runtime._stat_cache = None

    pgdg_dir = tmp_path / "pgdg"
    for ver in ("16", "19"):
        bdir = pgdg_dir / ver / "bin"
        bdir.mkdir(parents=True)
        for tool in ("pg_dump", "pg_restore"):
            (bdir / tool).write_text("#!/bin/sh\n", encoding="utf-8")

    monkeypatch.setattr(db_runtime, "_PGDG_BIN_ROOT", pgdg_dir)
    monkeypatch.setattr(mig.shutil, "which", lambda name: f"/usr/bin/{name}")

    target = mig.TargetDbConfig(
        host="pg19.remote.internal",
        port=5432,
        dbname="valhalla_pg19",
        user="tgtu",
        password="pg19_SECRET_pw!42",
        sslmode="require",
    )

    monkeypatch.setattr(
        mig,
        "_connect_pg",
        lambda **kw: _FakeConn(_FakeCursor(version_num=190001, version_str="PostgreSQL 19.1", create_priv=True, table_count=0)),
    )
    res_19 = mig.test_target_database(target)
    assert res_19.ok is True
    assert res_19.pg_version == "PostgreSQL 19.1"
    assert res_19.pg_version_num == 190001
    assert any(c.key == "version" and c.passed and "15–19" in c.label for c in res_19.checks)

    # PG 20+ rejected clearly
    monkeypatch.setattr(
        mig,
        "_connect_pg",
        lambda **kw: _FakeConn(_FakeCursor(version_num=200000, version_str="PostgreSQL 20.0", create_priv=True, table_count=0)),
    )
    res_20 = mig.test_target_database(target)
    assert res_20.ok is False
    assert any(c.key == "version" and not c.passed and "15–19" in c.detail for c in res_20.checks)

    # Full migration from local PG 16 -> external PG 19 selects v19 binaries
    monkeypatch.setattr(
        mig,
        "_connect_pg",
        lambda **kw: _FakeConn(_FakeCursor(version_num=190001, version_str="PostgreSQL 19.1", create_priv=True, table_count=0)),
    )
    monkeypatch.setattr(mig, "_get_source_pg_major", lambda info: 16)

    executed_bins = []

    class _DummyScalar:
        def scalar(self):
            return 1

    class _DummySession:
        def execute(self, stmt):
            return _DummyScalar()

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

    def _fake_run(cmd, env=None, capture_output=False, timeout=None, check=False):
        executed_bins.append(cmd[0])
        if Path(cmd[0]).name == "pg_dump":
            file_arg = cmd[cmd.index("-f") + 1]
            Path(file_arg).write_bytes(b"PGDMP_19")
        return subprocess.CompletedProcess(cmd, 0, stdout=b"", stderr=b"")

    monkeypatch.setattr(mig.subprocess, "run", _fake_run)
    monkeypatch.setattr(mig, "_verify_source_and_target_integrity", lambda **kw: ("head19", {"users": 2}))
    monkeypatch.setattr(mig, "reload_database_engine", lambda force=False: 1)
    monkeypatch.setattr(mig, "check_db_connectivity", lambda: (True, None))
    monkeypatch.setattr(database, "SessionLocal", lambda: _DummySession())

    migrated = mig.migrate_to_target_database(target)
    assert migrated.ok is True
    assert migrated.generation == 1
    assert len(executed_bins) == 2
    assert str(pgdg_dir / "19" / "bin" / "pg_dump") == executed_bins[0]
    assert str(pgdg_dir / "19" / "bin" / "pg_restore") == executed_bins[1]
    saved = db_runtime.load_runtime_db_config()
    assert saved is not None
    assert saved.host == "pg19.remote.internal"
    assert db_runtime.get_effective_db_info(include_secrets=False).mode == "external"


def test_rollback_to_local_database_same_and_cross_major_pg19_to_pg16(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(settings, "DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setattr(settings, "SECRET_KEY", "unit-test-secret-key-at-least-32-chars-long")
    monkeypatch.setattr(settings, "DATABASE_URL", "postgresql+psycopg2://postgres:local_pw_16@db:5432/valhalla_db")
    db_runtime._stat_cache = None

    pgdg_dir = tmp_path / "pgdg"
    for ver in ("16", "19"):
        bdir = pgdg_dir / ver / "bin"
        bdir.mkdir(parents=True)
        for tool in ("pg_dump", "pg_restore", "psql"):
            (bdir / tool).write_text("#!/bin/sh\n", encoding="utf-8")

    monkeypatch.setattr(db_runtime, "_PGDG_BIN_ROOT", pgdg_dir)
    monkeypatch.setattr(mig.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(
        mig,
        "_connect_pg",
        lambda **kw: _FakeConn(_FakeCursor(version_num=160004, version_str="PostgreSQL 16.4", create_priv=True, table_count=5)),
    )
    monkeypatch.setattr(mig, "_verify_source_and_target_integrity", lambda **kw: ("head16", {"users": 3}))
    monkeypatch.setattr(mig, "reload_database_engine", lambda force=False: 0)
    monkeypatch.setattr(mig, "check_db_connectivity", lambda: (True, None))

    class _DummyScalar:
        def scalar(self):
            return 3

    class _DummySession:
        def execute(self, stmt):
            return _DummyScalar()

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

    monkeypatch.setattr(database, "SessionLocal", lambda: _DummySession())

    # Subcase A: External PG 16 -> Local PG 16 uses v16 pg_dump & v16 pg_restore
    db_runtime.save_runtime_db_config(
        host="ext-pg16.example.com",
        port=5432,
        dbname="valhalla_ext",
        user="extu",
        password="ext_pw_16",
        sslmode="require",
    )
    monkeypatch.setattr(mig, "_get_source_pg_major", lambda info: 16)
    cmds_a = []

    def _fake_run_a(cmd, env=None, capture_output=False, timeout=None, check=False):
        cmds_a.append(list(cmd))
        if Path(cmd[0]).name == "pg_dump":
            file_arg = cmd[cmd.index("-f") + 1]
            Path(file_arg).write_bytes(b"PGDMP_16")
        return subprocess.CompletedProcess(cmd, 0, stdout=b"", stderr=b"")

    monkeypatch.setattr(mig.subprocess, "run", _fake_run_a)
    res_a = mig.rollback_to_local_database()
    assert res_a.ok is True
    assert res_a.generation == 0
    assert res_a.host == "db"
    assert db_runtime.load_runtime_db_config() is None
    assert not db_runtime.is_migration_in_progress()
    assert str(pgdg_dir / "16" / "bin" / "pg_dump") == cmds_a[0][0]
    assert str(pgdg_dir / "16" / "bin" / "pg_restore") == cmds_a[1][0]
    assert "--clean" in cmds_a[1] and "--if-exists" in cmds_a[1]

    # Subcase B: External PG 19 -> Local PG 16 strips `SET transaction_timeout` and uses v19 psql atomically
    db_runtime.save_runtime_db_config(
        host="ext-pg19.example.com",
        port=5432,
        dbname="valhalla_pg19",
        user="extu",
        password="ext_pw_19",
        sslmode="require",
    )
    monkeypatch.setattr(mig, "_get_source_pg_major", lambda info: 19)
    cmds_b = []
    psql_sql_seen = []

    def _fake_run_b(cmd, env=None, capture_output=False, timeout=None, check=False):
        cmds_b.append(list(cmd))
        tool = Path(cmd[0]).name
        if tool == "pg_dump":
            Path(cmd[cmd.index("-f") + 1]).write_bytes(b"PGDMP_19")
        elif tool == "pg_restore":
            raw_sql_out = Path(cmd[cmd.index("-f") + 1])
            raw_sql_out.write_text(
                "\\restrict abcdef1234\nSET statement_timeout = 0;\nSET transaction_timeout = 0;\nINSERT INTO users VALUES (1);\n\\unrestrict abcdef1234\n",
                encoding="utf-8",
            )
        elif tool == "psql":
            clean_sql_in = Path(cmd[cmd.index("-f") + 1]).read_text(encoding="utf-8")
            psql_sql_seen.append(clean_sql_in)
        return subprocess.CompletedProcess(cmd, 0, stdout=b"", stderr=b"")

    monkeypatch.setattr(mig.subprocess, "run", _fake_run_b)
    res_b = mig.rollback_to_local_database()
    assert res_b.ok is True
    assert res_b.generation == 0
    assert db_runtime.load_runtime_db_config() is None
    assert not db_runtime.is_migration_in_progress()
    assert str(pgdg_dir / "19" / "bin" / "pg_dump") == cmds_b[0][0]
    assert str(pgdg_dir / "19" / "bin" / "pg_restore") == cmds_b[1][0]
    assert str(pgdg_dir / "19" / "bin" / "psql") == cmds_b[2][0]
    assert "SET transaction_timeout" not in psql_sql_seen[0]
    assert "INSERT INTO users VALUES (1);" in psql_sql_seen[0]
    assert "\\restrict abcdef1234" in psql_sql_seen[0]


def test_rollback_guards_and_snapshot_export(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(settings, "DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setattr(settings, "SECRET_KEY", "unit-test-secret-key-at-least-32-chars-long")
    monkeypatch.setattr(settings, "DATABASE_URL", "postgresql+psycopg2://postgres:local_pw@db:5432/valhalla_db")
    db_runtime._stat_cache = None

    # Guard: cannot rollback when already running on local DB
    with pytest.raises(mig.DbMigrationValidationError, match="already running on a local"):
        mig.rollback_to_local_database()

    # Guard: unreachable local container fails cleanly and leaves external override intact
    db_runtime.save_runtime_db_config(
        host="ext-pg.example.com",
        port=5432,
        dbname="valhalla_ext",
        user="extu",
        password="ext_pw",
        sslmode="require",
    )
    monkeypatch.setattr(mig.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(mig, "_connect_pg", lambda **kw: (_ for _ in ()).throw(OSError("connection refused")))

    with pytest.raises(mig.DbMigrationError, match="start-local-db"):
        mig.rollback_to_local_database()
    assert db_runtime.load_runtime_db_config() is not None
    assert not db_runtime.is_migration_in_progress()

    # Snapshot export creates temp file safely without exposing password on CLI
    monkeypatch.setattr(mig, "_get_source_pg_major", lambda info: 19)

    def _fake_snap_run(cmd, env=None, capture_output=False, timeout=None, check=False):
        assert "ext_pw" not in " ".join(cmd)
        assert env["PGPASSWORD"] == "ext_pw"
        Path(cmd[cmd.index("-f") + 1]).write_bytes(b"PGDMP_EXPORT")
        return subprocess.CompletedProcess(cmd, 0, stdout=b"", stderr=b"")

    monkeypatch.setattr(mig.subprocess, "run", _fake_snap_run)
    snap_path, snap_name = mig.create_active_db_snapshot()
    try:
        assert snap_path.exists()
        assert snap_name.startswith("valhalla_valhalla_ext_") and snap_name.endswith(".dump")
    finally:
        if snap_path.exists():
            snap_path.unlink()


def test_source_pg_version_detection_uses_timeout_and_fails_safely_without_fallback(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(settings, "DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setattr(settings, "SECRET_KEY", "unit-test-secret-key-at-least-32-chars-long")
    monkeypatch.setattr(settings, "DATABASE_URL", "postgresql+psycopg2://postgres:local_pw_16@db:5432/valhalla_db")
    db_runtime._stat_cache = None

    pgdg_dir = tmp_path / "pgdg"
    for ver in ("16", "19"):
        bdir = pgdg_dir / ver / "bin"
        bdir.mkdir(parents=True)
        for tool in ("pg_dump", "pg_restore", "psql"):
            (bdir / tool).write_text("#!/bin/sh\n", encoding="utf-8")

    monkeypatch.setattr(db_runtime, "_PGDG_BIN_ROOT", pgdg_dir)
    monkeypatch.setattr(mig.shutil, "which", lambda name: f"/usr/bin/{name}")

    db_runtime.save_runtime_db_config(
        host="aiven-pg18.example.com",
        port=25060,
        dbname="defaultdb",
        user="avnadmin",
        password="super_secret_aiven_pw",
        sslmode="require",
    )
    source_info = db_runtime.get_effective_db_info(include_secrets=True)

    # 1. _get_source_pg_major passes `timeout=3` (not `connect_timeout`) and returns 18 for 180007
    connect_kwargs_seen = []

    class _StrictConn(_FakeConn):
        closed = False

        def close(self):
            self.closed = True

    class _SourceVersionCursor(_FakeCursor):
        def execute(self, sql, params=None):
            if sql.strip() == "SELECT current_setting('server_version_num')::int":
                self._last = (self.version_num,)
            else:
                super().execute(sql, params)

    def _strict_connect_pg(*, host, port, dbname, user, password, sslmode, timeout=10):
        connect_kwargs_seen.append({"host": host, "port": port, "sslmode": sslmode, "timeout": timeout})
        if host == "aiven-pg18.example.com":
            return _StrictConn(_SourceVersionCursor(version_num=180007, version_str="PostgreSQL 18.7", create_priv=True, table_count=5))
        return _StrictConn(_SourceVersionCursor(version_num=160016, version_str="PostgreSQL 16.16", create_priv=True, table_count=5))

    monkeypatch.setattr(mig, "_connect_pg", _strict_connect_pg)
    assert mig._get_source_pg_major(source_info) == 18
    assert connect_kwargs_seen[-1]["timeout"] == 3
    assert connect_kwargs_seen[-1]["sslmode"] == "require"

    # 2. Full rollback from PG 18.7 -> Local PG 16.16 selects v19 pg_dump, v19 pg_restore, v19 psql
    monkeypatch.setattr(mig, "_verify_source_and_target_integrity", lambda **kw: ("head18", {"users": 3}))
    monkeypatch.setattr(mig, "reload_database_engine", lambda force=False: 0)
    monkeypatch.setattr(mig, "check_db_connectivity", lambda: (True, None))

    class _DummyScalar:
        def scalar(self):
            return 3

    class _DummySession:
        def execute(self, stmt):
            return _DummyScalar()

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

    monkeypatch.setattr(database, "SessionLocal", lambda: _DummySession())

    cmds_pg18 = []

    def _fake_run_pg18(cmd, env=None, capture_output=False, timeout=None, check=False):
        cmds_pg18.append(list(cmd))
        tool = Path(cmd[0]).name
        if tool == "pg_dump":
            Path(cmd[cmd.index("-f") + 1]).write_bytes(b"PGDMP_18")
        elif tool == "pg_restore":
            Path(cmd[cmd.index("-f") + 1]).write_text("SET transaction_timeout = 0;\nSELECT 1;\n", encoding="utf-8")
        return subprocess.CompletedProcess(cmd, 0, stdout=b"", stderr=b"")

    monkeypatch.setattr(mig.subprocess, "run", _fake_run_pg18)
    res_18 = mig.rollback_to_local_database()
    assert res_18.ok is True
    assert str(pgdg_dir / "19" / "bin" / "pg_dump") == cmds_pg18[0][0]
    assert str(pgdg_dir / "19" / "bin" / "pg_restore") == cmds_pg18[1][0]
    assert str(pgdg_dir / "19" / "bin" / "psql") == cmds_pg18[2][0]

    # 3. Source version detection failure aborts rollback BEFORE pg_dump and never leaks password
    db_runtime.save_runtime_db_config(
        host="aiven-pg18.example.com",
        port=25060,
        dbname="defaultdb",
        user="avnadmin",
        password="super_secret_aiven_pw",
        sslmode="require",
    )

    def _failing_source_connect(*, host, port, dbname, user, password, sslmode, timeout=10):
        if host == "aiven-pg18.example.com":
            raise RuntimeError(f"auth failed for password={password}")
        return _StrictConn(_FakeCursor(version_num=160016, version_str="PostgreSQL 16.16", create_priv=True, table_count=5))

    monkeypatch.setattr(mig, "_connect_pg", _failing_source_connect)
    subprocess_called = []
    monkeypatch.setattr(mig.subprocess, "run", lambda *a, **kw: subprocess_called.append(a))

    with pytest.raises(mig.DbMigrationError, match="Unable to detect source PostgreSQL version") as exc_info:
        mig.rollback_to_local_database()
    assert "super_secret_aiven_pw" not in str(exc_info.value)
    assert subprocess_called == []
    assert db_runtime.load_runtime_db_config() is not None

    # 4. Source PG 20 (newer than installed v19) fails BEFORE running pg_dump (no fallback to v16)
    def _pg20_connect(*, host, port, dbname, user, password, sslmode, timeout=10):
        if host == "aiven-pg18.example.com":
            return _StrictConn(_SourceVersionCursor(version_num=200001, version_str="PostgreSQL 20.1", create_priv=True, table_count=5))
        return _StrictConn(_SourceVersionCursor(version_num=160016, version_str="PostgreSQL 16.16", create_priv=True, table_count=5))

    monkeypatch.setattr(mig, "_connect_pg", _pg20_connect)
    with pytest.raises(mig.DbMigrationError, match="older than PostgreSQL 20"):
        mig.rollback_to_local_database()
    assert subprocess_called == []


def test_downgrade_sql_drops_dependent_foreign_keys_before_primary_keys(tmp_path: Path, monkeypatch):
    """Downgrade SQL must drop public FKs (without CASCADE) before pg_restore drops pk_subjects, while preserving constraints."""
    raw_sql = tmp_path / "raw.sql"
    clean_sql = tmp_path / "clean.sql"
    raw_sql.write_text(
        "\n".join(
            [
                "\\restrict token123",
                "SET statement_timeout = 0;",
                "SET transaction_timeout = 0;",
                "SELECT pg_catalog.set_config('search_path', '', false);",
                "ALTER TABLE ONLY public.subjects DROP CONSTRAINT IF EXISTS pk_subjects;",
                "DROP TABLE IF EXISTS public.subjects;",
                "CREATE TABLE public.subjects (id uuid NOT NULL, name text NOT NULL);",
                "CREATE TABLE public.courses (id uuid NOT NULL, subject_id uuid NOT NULL);",
                "ALTER TABLE ONLY public.subjects ADD CONSTRAINT pk_subjects PRIMARY KEY (id);",
                "ALTER TABLE ONLY public.courses ADD CONSTRAINT fk_courses_subject_id_subjects FOREIGN KEY (subject_id) REFERENCES public.subjects(id);",
                "\\unrestrict token123",
                "",
            ]
        ),
        encoding="utf-8",
    )

    mig._prepare_downgrade_sql(raw_sql, clean_sql)
    out = clean_sql.read_text(encoding="utf-8")

    # 1. PG 17+ transaction_timeout is stripped; restrict/search_path preserved
    assert "SET transaction_timeout" not in out
    assert "\\restrict token123" in out
    assert "\\unrestrict token123" in out

    # 2. Pre-cleanup drops only contype = 'f' in public without CASCADE, after search_path and before DROP CONSTRAINT pk_subjects
    search_path_idx = out.index("set_config('search_path', '', false)")
    preclean_idx = out.index("con.contype = 'f'")
    drop_pk_idx = out.index("ALTER TABLE ONLY public.subjects DROP CONSTRAINT IF EXISTS pk_subjects;")
    assert search_path_idx < preclean_idx < drop_pk_idx
    assert "DROP CONSTRAINT IF EXISTS %I'" in out
    assert "CASCADE" not in out.upper()

    # 3. Both pk_subjects and fk_courses_subject_id_subjects are recreated in the restored SQL
    assert "ALTER TABLE ONLY public.subjects ADD CONSTRAINT pk_subjects PRIMARY KEY (id);" in out
    assert "ALTER TABLE ONLY public.courses ADD CONSTRAINT fk_courses_subject_id_subjects FOREIGN KEY (subject_id) REFERENCES public.subjects(id);" in out

    # 4. Also verify rollback_to_local_database invokes psql with --single-transaction and ON_ERROR_STOP=1
    monkeypatch.setattr(settings, "DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setattr(settings, "SECRET_KEY", "unit-test-secret-key-at-least-32-chars-long")
    monkeypatch.setattr(settings, "DATABASE_URL", "postgresql+psycopg2://postgres:local_pw_16@db:5432/valhalla_db")
    db_runtime._stat_cache = None

    pgdg_dir = tmp_path / "pgdg"
    for ver in ("16", "19"):
        bdir = pgdg_dir / ver / "bin"
        bdir.mkdir(parents=True)
        for tool in ("pg_dump", "pg_restore", "psql"):
            (bdir / tool).write_text("#!/bin/sh\n", encoding="utf-8")

    monkeypatch.setattr(db_runtime, "_PGDG_BIN_ROOT", pgdg_dir)
    monkeypatch.setattr(mig.shutil, "which", lambda name: f"/usr/bin/{name}")
    db_runtime.save_runtime_db_config(
        host="aiven-pg18.example.com",
        port=25060,
        dbname="defaultdb",
        user="avnadmin",
        password="ext_pw_18",
        sslmode="require",
    )

    class _SourceVersionCursor(_FakeCursor):
        def execute(self, sql, params=None):
            if sql.strip() == "SELECT current_setting('server_version_num')::int":
                self._last = (self.version_num,)
            else:
                super().execute(sql, params)

    monkeypatch.setattr(
        mig,
        "_connect_pg",
        lambda **kw: _FakeConn(
            _SourceVersionCursor(
                version_num=180007 if kw["host"] == "aiven-pg18.example.com" else 160016,
                version_str="PostgreSQL 18.7" if kw["host"] == "aiven-pg18.example.com" else "PostgreSQL 16.16",
                create_priv=True,
                table_count=5,
            )
        ),
    )
    monkeypatch.setattr(mig, "_verify_source_and_target_integrity", lambda **kw: ("head18", {"subjects": 2}))
    monkeypatch.setattr(mig, "reload_database_engine", lambda force=False: 0)
    monkeypatch.setattr(mig, "check_db_connectivity", lambda: (True, None))

    class _DummyScalar:
        def scalar(self):
            return 2

    class _DummySession:
        def execute(self, stmt):
            return _DummyScalar()

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

    monkeypatch.setattr(database, "SessionLocal", lambda: _DummySession())

    seen_psql_cmds = []
    seen_psql_sql = []

    def _fake_run(cmd, env=None, capture_output=False, timeout=None, check=False):
        tool = Path(cmd[0]).name
        if tool == "pg_dump":
            Path(cmd[cmd.index("-f") + 1]).write_bytes(b"PGDMP_18")
        elif tool == "pg_restore":
            Path(cmd[cmd.index("-f") + 1]).write_text(raw_sql.read_text(encoding="utf-8"), encoding="utf-8")
        elif tool == "psql":
            seen_psql_cmds.append(list(cmd))
            seen_psql_sql.append(Path(cmd[cmd.index("-f") + 1]).read_text(encoding="utf-8"))
        return subprocess.CompletedProcess(cmd, 0, stdout=b"", stderr=b"")

    monkeypatch.setattr(mig.subprocess, "run", _fake_run)
    res = mig.rollback_to_local_database()
    assert res.ok is True
    assert "--single-transaction" in seen_psql_cmds[0]
    assert "ON_ERROR_STOP=1" in seen_psql_cmds[0]
    assert "con.contype = 'f'" in seen_psql_sql[0]
    assert "ADD CONSTRAINT pk_subjects PRIMARY KEY" in seen_psql_sql[0]
    assert "ADD CONSTRAINT fk_courses_subject_id_subjects FOREIGN KEY" in seen_psql_sql[0]
