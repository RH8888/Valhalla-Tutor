import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.database import check_db_connectivity
from app.core.schema_version import (
    check_schema_compatibility,
    clear_expected_heads_cache,
    detect_destructive_operations,
    get_expected_alembic_heads,
)
from app.services.system_service import set_maintenance_state

ROOT = Path(__file__).resolve().parents[1]


def test_schema_compatibility_statuses_and_destructive_detection(tmp_path):
    clear_expected_heads_cache()
    versions_dir = tmp_path / "alembic" / "versions"
    versions_dir.mkdir(parents=True)
    ini_path = tmp_path / "alembic.ini"
    ini_path.write_text(
        "[alembic]\nscript_location = %(here)s/alembic\n",
        encoding="utf-8",
    )
    (tmp_path / "alembic" / "env.py").write_text("# stub\n", encoding="utf-8")

    rev1 = versions_dir / "0001_initial.py"
    rev1.write_text(
        'revision = "rev001"\n'
        'down_revision = None\n'
        'def upgrade():\n'
        '    op.create_table("items")\n'
        'def downgrade():\n'
        '    op.drop_table("items")\n',
        encoding="utf-8",
    )
    rev2 = versions_dir / "0002_drop_legacy.py"
    rev2.write_text(
        'revision = "rev002"\n'
        'down_revision = "rev001"\n'
        'def upgrade():\n'
        '    op.drop_column("items", "old_col")\n'
        '    op.execute("DELETE FROM items WHERE stale = true")\n'
        'def downgrade():\n'
        '    pass\n',
        encoding="utf-8",
    )

    assert detect_destructive_operations(rev1) == []
    assert set(detect_destructive_operations(rev2)) == {"drop_column", "execute"}

    heads = get_expected_alembic_heads(ini_path)
    assert heads == ("rev002",)

    db_file = tmp_path / "test.db"
    eng = create_engine(f"sqlite:///{db_file}")
    try:
        with eng.connect() as conn:
            # Missing alembic_version: skipped if not strict, uninitialized if strict
            non_strict = check_schema_compatibility(conn, strict=False, alembic_ini_path=ini_path)
            assert non_strict.compatible is True
            assert non_strict.status == "skipped"

            uninit = check_schema_compatibility(conn, strict=True, alembic_ini_path=ini_path)
            assert uninit.compatible is False
            assert uninit.status == "uninitialized"
            assert uninit.pending_revisions == ("rev001", "rev002")
            assert uninit.destructive_revisions == ("rev002",)

        with eng.begin() as conn:
            conn.execute(text("CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL)"))
            conn.execute(text("INSERT INTO alembic_version (version_num) VALUES ('rev001')"))

        with eng.connect() as conn:
            behind = check_schema_compatibility(conn, strict=True, alembic_ini_path=ini_path)
            assert behind.compatible is False
            assert behind.status == "behind"
            assert behind.pending_revisions == ("rev002",)
            assert behind.destructive_revisions == ("rev002",)

        with eng.begin() as conn:
            conn.execute(text("UPDATE alembic_version SET version_num = 'rev002'"))

        with eng.connect() as conn:
            ok_res = check_schema_compatibility(conn, strict=True, alembic_ini_path=ini_path)
            assert ok_res.compatible is True
            assert ok_res.status == "ok"

        with eng.begin() as conn:
            conn.execute(text("UPDATE alembic_version SET version_num = 'rev999_future'"))

        with eng.connect() as conn:
            ahead = check_schema_compatibility(conn, strict=True, alembic_ini_path=ini_path)
            assert ahead.compatible is False
            assert ahead.status == "ahead"
    finally:
        eng.dispose()
        clear_expected_heads_cache()


def test_health_ready_and_db_enforce_schema_and_lifecycle_markers(
    client: TestClient, db_session: Session, monkeypatch, tmp_path
):
    uploads_dir = tmp_path / "uploads"
    data_dir = tmp_path / "data"
    uploads_dir.mkdir()
    data_dir.mkdir()
    monkeypatch.setattr(settings, "UPLOAD_DIR", str(uploads_dir))
    monkeypatch.setattr(settings, "DATA_DIR", str(data_dir))

    # Admin maintenance mode should NOT break /health/ready for deployment probes
    set_maintenance_state(db_session, enabled=True, message="Planned maintenance")

    ready_res = client.get("/health/ready")
    assert ready_res.status_code == 200
    ready_data = ready_res.json()
    assert ready_data["status"] == "ready"
    assert ready_data["ok"] is True
    assert ready_data["failed_subsystems"] == []
    assert ready_data["checks"]["lifecycle"]["status"] == "ok"

    # Lifecycle marker (.deploy-migration-in-progress) fails /health/ready closed
    deploy_marker = data_dir / ".deploy-migration-in-progress"
    deploy_marker.mkdir()
    res_deploy_marker = client.get("/health/ready")
    assert res_deploy_marker.status_code == 503
    assert "lifecycle" in res_deploy_marker.json()["failed_subsystems"]
    assert res_deploy_marker.json()["checks"]["lifecycle"]["reason"] == "deploy_migration_in_progress"
    deploy_marker.rmdir()

    # Lifecycle marker (.restore-in-progress) fails /health/ready closed
    restore_marker = data_dir / ".restore-in-progress"
    restore_marker.mkdir()
    res_restore_marker = client.get("/health/ready")
    assert res_restore_marker.status_code == 503
    assert res_restore_marker.json()["checks"]["lifecycle"]["reason"] == "restore_in_progress"
    restore_marker.rmdir()

    # Incompatible Alembic revision in DB fails BOTH /health/db and /health/ready
    db_session.execute(text("CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL)"))
    db_session.execute(text("INSERT INTO alembic_version (version_num) VALUES ('incompatible_future_rev')"))
    db_session.commit()

    ok_conn, err_msg = check_db_connectivity(session=db_session)
    assert ok_conn is False
    assert err_msg and "Schema incompatible" in err_msg

    db_res = client.get("/health/db")
    assert db_res.status_code == 503
    assert db_res.json()["reason"] == "schema_incompatible"
    assert "incompatible_future_rev" not in db_res.text

    ready_incompat = client.get("/health/ready")
    assert ready_incompat.status_code == 503
    assert ready_incompat.json()["status"] == "not_ready"
    assert "db" in ready_incompat.json()["failed_subsystems"]
    assert ready_incompat.json()["checks"]["db"]["reason"] == "schema_incompatible"

    # Matching head restores readiness
    expected_head = get_expected_alembic_heads()[0]
    db_session.execute(text("UPDATE alembic_version SET version_num = :rev"), {"rev": expected_head})
    db_session.commit()

    assert client.get("/health/ready").status_code == 200

    # Storage failure fails /health/ready
    with patch("app.services.health_service._probe_dir_writable", side_effect=PermissionError("read-only")):
        storage_fail = client.get("/health/ready")
        assert storage_fail.status_code == 503
        assert "storage" in storage_fail.json()["failed_subsystems"]

    # UI failure fails /health/ready
    with patch("app.services.health_service.get_static_dir_path", return_value=tmp_path / "missing_static"):
        ui_fail = client.get("/health/ready")
        assert ui_fail.status_code == 503
        assert "ui" in ui_fail.json()["failed_subsystems"]


def test_cli_check_schema_and_migration_plan(tmp_path):
    db_file = tmp_path / "cli_schema.db"
    db_url = f"sqlite:///{db_file}"
    env = {
        **dict(__import__("os").environ),
        "DATABASE_URL": db_url,
        "DATA_DIR": str(tmp_path / "data"),
        "UPLOAD_DIR": str(tmp_path / "uploads"),
    }

    # Uninitialized DB: migration-plan exits 0 (pending > 0), check-schema exits 1
    plan_uninit = subprocess.run(
        [sys.executable, "-m", "app.cli", "migration-plan"],
        cwd=ROOT, env=env, capture_output=True, text=True,
    )
    assert plan_uninit.returncode == 0, plan_uninit.stderr
    assert "status=uninitialized" in plan_uninit.stdout
    assert "pending_count=" in plan_uninit.stdout

    chk_fail = subprocess.run(
        [sys.executable, "-m", "app.cli", "check-schema"],
        cwd=ROOT, env=env, capture_output=True, text=True,
    )
    assert chk_fail.returncode == 1

    # Ahead DB: migration-plan exits 2, check-schema exits 1
    eng = create_engine(db_url)
    with eng.begin() as conn:
        conn.execute(text("CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL)"))
        conn.execute(text("INSERT INTO alembic_version (version_num) VALUES ('future_rev_999')"))
    eng.dispose()

    plan_ahead = subprocess.run(
        [sys.executable, "-m", "app.cli", "migration-plan"],
        cwd=ROOT, env=env, capture_output=True, text=True,
    )
    assert plan_ahead.returncode == 2
    assert "status=ahead" in plan_ahead.stdout

    # Head DB: migration-plan exits 0 with pending_count=0, check-schema exits 0
    head_rev = get_expected_alembic_heads()[0]
    eng = create_engine(db_url)
    with eng.begin() as conn:
        conn.execute(text("UPDATE alembic_version SET version_num = :rev"), {"rev": head_rev})
    eng.dispose()

    plan_ok = subprocess.run(
        [sys.executable, "-m", "app.cli", "migration-plan"],
        cwd=ROOT, env=env, capture_output=True, text=True,
    )
    assert plan_ok.returncode == 0
    assert "status=ok" in plan_ok.stdout
    assert "pending_count=0" in plan_ok.stdout

    chk_ok = subprocess.run(
        [sys.executable, "-m", "app.cli", "check-schema"],
        cwd=ROOT, env=env, capture_output=True, text=True,
    )
    assert chk_ok.returncode == 0
    assert "status=ok" in chk_ok.stdout


def test_compose_dockerfile_and_entrypoint_defaults():
    compose_text = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    assert "AUTO_MIGRATE=false" in compose_text
    assert "http://localhost:8000/health/ready" in compose_text

    dockerfile_text = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    assert "http://localhost:8000/health/ready" in dockerfile_text

    env_example = (ROOT / ".env.example").read_text(encoding="utf-8")
    assert "AUTO_MIGRATE=false" in env_example

    entrypoint = (ROOT / "scripts" / "entrypoint.sh").read_text(encoding="utf-8")
    assert ".deploy-migration-in-progress" in entrypoint
    assert 'AUTO_MIGRATE:-false' in entrypoint
    assert "check-schema" in entrypoint
