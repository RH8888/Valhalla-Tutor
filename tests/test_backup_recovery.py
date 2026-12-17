import hashlib
import io
import os
import shutil
import subprocess
import sys
import tarfile
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from threading import Event
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session

from app.models.settings import TelegramBackupSettings
from app.services import telegram_backup_service as backup
from scripts.verify_backup import verify_bundle


ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def postgres():
    url = os.environ.get("BACKUP_TEST_POSTGRES_URL")
    if not url:
        pytest.skip("Set BACKUP_TEST_POSTGRES_URL to a disposable local PostgreSQL server")
    admin_url = make_url(url).set(drivername="postgresql+psycopg2")
    if admin_url.host not in ("localhost", "127.0.0.1", "::1") or admin_url.database != "postgres":
        pytest.fail("Backup tests require the postgres database on a disposable loopback server")
    admin = create_engine(admin_url, isolation_level="AUTOCOMMIT")
    name = f"valhalla_backup_test_{uuid4().hex}"
    with admin.connect() as conn:
        conn.exec_driver_sql(f"CREATE DATABASE {name}")
    engine = create_engine(admin_url.set(database=name), pool_size=1, max_overflow=0)
    try:
        yield engine
    finally:
        engine.dispose()
        with admin.connect() as conn:
            conn.exec_driver_sql(f"DROP DATABASE {name} WITH (FORCE)")
        admin.dispose()


def test_postgres_scheduler_lock_survives_orm_commit_and_cleans_up(postgres, monkeypatch):
    TelegramBackupSettings.__table__.create(postgres)
    due = datetime(2020, 1, 1, tzinfo=timezone.utc)
    with Session(postgres) as db:
        settings = backup.update_telegram_settings(
            db, enabled=True, chat_id="1", new_bot_token="synthetic", schedule_enabled=True,
        )
        settings.next_run_at = due
        db.commit()

    entered, finish = Event(), Event()

    def delivery(db, **kwargs):
        db.execute(text("SELECT 1"))
        db.commit()
        entered.set()
        assert finish.wait(10)

    def tick():
        with Session(postgres) as db:
            return backup.run_scheduled_backup_tick(db)

    def assert_released():
        with postgres.connect() as conn:
            assert conn.scalar(text("SELECT pg_try_advisory_xact_lock(:id)"), {"id": backup._SCHEDULER_ADVISORY_LOCK_ID})

    def change_schedule(enabled):
        with Session(postgres) as db:
            settings = backup.get_or_create_telegram_settings(db)
            settings.schedule_enabled = enabled
            settings.next_run_at = due
            db.commit()

    monkeypatch.setattr(backup, "create_and_deliver_manual_backup", delivery)
    with ThreadPoolExecutor(max_workers=1) as pool:
        result = pool.submit(tick)
        try:
            assert entered.wait(10)
            assert tick() is False
        finally:
            finish.set()
        assert result.result(timeout=10) is True
    assert_released()

    change_schedule(False)
    assert tick() is False
    assert_released()
    change_schedule(True)

    def failed_delivery(db, **kwargs):
        db.execute(text("SELECT 1 / 0"))

    monkeypatch.setattr(backup, "create_and_deliver_manual_backup", failed_delivery)
    assert tick() is True
    assert_released()
    with Session(postgres) as db:
        settings = backup.get_or_create_telegram_settings(db)
        assert settings.last_backup_success is False
        assert settings.next_run_at > due
    change_schedule(True)
    monkeypatch.setattr(backup, "create_and_deliver_manual_backup", delivery)
    assert tick() is True
    assert_released()

    def failed_due_check(db):
        raise RuntimeError("load settings failed")

    monkeypatch.setattr(backup, "get_or_create_telegram_settings", failed_due_check)
    with pytest.raises(RuntimeError, match="load settings failed"):
        tick()
    assert_released()


def add_bytes(archive, name, data):
    item = tarfile.TarInfo(name)
    item.size = len(data)
    archive.addfile(item, io.BytesIO(data))


def write_bundle(path, dump, *, fault=None):
    uploads = io.BytesIO()
    with tarfile.open(fileobj=uploads, mode="w:gz") as archive:
        root = tarfile.TarInfo("uploads")
        root.type = tarfile.DIRTYPE
        archive.addfile(root)
        add_bytes(archive, "uploads/report.txt", b"synthetic upload")
        if fault == "link":
            link = tarfile.TarInfo("uploads/unsafe")
            link.type = tarfile.SYMTYPE
            link.linkname = "../outside"
            archive.addfile(link)
        if fault == "traversal":
            add_bytes(archive, "uploads/../outside", b"unsafe")
    files = {"db.dump": dump, "uploads.tar.gz": uploads.getvalue(), "metadata.txt": b"synthetic\n"}
    manifest = "".join(f"{hashlib.sha256(data).hexdigest()}  {name}\n" for name, data in files.items())
    if fault == "manifest":
        manifest += manifest.splitlines()[0] + "\n"
    if fault == "checksum":
        files["metadata.txt"] = b"changed"
    with tarfile.open(path, "w:gz") as archive:
        for name, data in files.items():
            add_bytes(archive, name, data)
        add_bytes(archive, "SHA256SUMS", manifest.encode("ascii"))


@pytest.mark.parametrize("fault", ["manifest", "checksum", "link", "traversal"])
def test_bundle_verification_rejects_bad_content(tmp_path, fault):
    bundle = tmp_path / "bundle.tar.gz"
    write_bundle(bundle, b"synthetic dump", fault=fault)
    with pytest.raises((KeyError, ValueError)):
        verify_bundle(bundle, tmp_path / "verified")
    assert not (tmp_path / "outside").exists()


@pytest.fixture
def compose_stub(postgres, tmp_path):
    if os.name != "posix" or not all(shutil.which(tool) for tool in ("pg_dump", "pg_restore", "bash", "flock")):
        pytest.skip("Shell recovery tests need Linux PostgreSQL client tools")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    state = tmp_path / "writers"
    state.write_text("web_blue\nweb_green\nweb\n")
    trace = tmp_path / "compose-trace"
    data = tmp_path / "data"
    data.mkdir()
    uploads = tmp_path / "uploads"
    uploads.mkdir()
    env = {
        **os.environ,
        "PATH": os.pathsep.join((str(bin_dir), str(Path(sys.executable).parent), os.environ["PATH"])),
        "DATABASE_URL": postgres.url.render_as_string(hide_password=False),
        "DATA_DIR": str(data),
        "UPLOAD_DIR": str(uploads),
        "ENV_FILE": str(tmp_path / "nonexistent.env"),
        "STUB_STATE": str(state),
        "STUB_TRACE": str(trace),
        "PYTHONPATH": str(ROOT),
        "BACKUP_AGE_RECIPIENT": "",
        "BACKUP_ENCRYPTION_KEY": "",
        "BACKUP_PASSPHRASE_FILE": "",
    }
    docker = bin_dir / "docker"
    docker.write_text("""#!/usr/bin/env python
import os
import subprocess
import sys
from pathlib import Path

args = sys.argv[2:]
while args[0] in ('--project-directory', '-f', '--profile'):
    args = args[2:]
command, *args = args
state = Path(os.environ["STUB_STATE"])
with Path(os.environ["STUB_TRACE"]).open("a") as trace:
    if command in ("stop", "start"):
        print(command, *args, file=trace)
    if "--age-stdin" in args:
        print("age-stdin", file=trace)
    if "--single-transaction" in " ".join(args):
        assert not state.read_text(), "database restored while writers were running"
        print("restore-db", file=trace)
    if ".restore-stage." in " ".join(args):
        assert not state.read_text(), "files restored while writers were running"
        print("restore-uploads", file=trace)
        if os.environ.get("STUB_FAIL_UPLOAD") == "1":
            sys.exit(1)
if command == "version" or command == "up":
    pass
elif command == "config":
    print("web_blue\\nweb_green\\nweb\\ndb")
elif command == "ps":
    print(state.read_text(), end="")
elif command == "stop":
    state.write_text("")
elif command == "start":
    state.write_text("".join(service + "\\n" for service in args))
elif command in ("run", "exec"):
    cmd = args[6:] if command == "run" else args[2:]
    if cmd[0] == "tar":
        cmd = ["tar", "-czf", "-", "-C", str(Path(os.environ["UPLOAD_DIR"]).parent), "uploads"]
    if cmd[0] != "curl":
        sys.exit(subprocess.run(cmd).returncode)
else:
    sys.exit("Unexpected Compose call")
""")
    docker.chmod(0o700)
    return env, data, uploads, state, trace


def test_restore_rejects_bad_backups_stops_writers_and_recovers(
    postgres, compose_stub, backup_identity, tmp_path,
):
    env, data, uploads, state, trace = compose_stub
    with postgres.begin() as conn:
        conn.exec_driver_sql("CREATE TABLE recovery_sample (content text)")
        conn.exec_driver_sql("INSERT INTO recovery_sample VALUES ('from backup')")
    dump = subprocess.check_output([
        "pg_dump", "-Fc", postgres.url.set(drivername="postgresql").render_as_string(hide_password=False),
    ])
    with postgres.begin() as conn:
        conn.exec_driver_sql("UPDATE recovery_sample SET content = 'live'")
    (uploads / "old.txt").write_text("live upload")

    def restore(path, identity=backup_identity, *options, **env_overrides):
        return subprocess.run(
            ["bash", ROOT / "scripts/restore.sh", "--yes", "--identity-file", identity, *options, path],
            cwd=ROOT, env={**env, **env_overrides}, capture_output=True, text=True, timeout=90,
        )

    def encrypt(archive):
        return subprocess.check_output(["age", "-r", backup.settings.BACKUP_AGE_RECIPIENT, archive])

    bundle = tmp_path / "bundle.tar.gz"
    write_bundle(bundle, dump)
    result = restore(bundle, backup_identity, "--dry-run")
    assert result.returncode == 0, result.stdout + result.stderr
    if shutil.which("openssl"):
        passphrase = tmp_path / "synthetic-passphrase"
        passphrase.write_text("test-only passphrase\n")
        legacy = tmp_path / "legacy.tar.gz.enc"
        subprocess.run(
            ["openssl", "enc", "-aes-256-cbc", "-pbkdf2", "-iter", "100000",
             "-in", bundle, "-out", legacy, "-pass", f"file:{passphrase}"],
            check=True,
        )
        result = restore(legacy, backup_identity, "--dry-run", "--passphrase-file", passphrase)
        assert result.returncode == 0, result.stdout + result.stderr

    ciphertext = encrypt(bundle)
    encrypted = tmp_path / "bundle.tar.gz.age"
    encrypted.write_bytes(ciphertext)
    wrong_identity = tmp_path / "wrong.agekey"
    subprocess.run(["age-keygen", "-o", wrong_identity], check=True, capture_output=True)
    assert restore(encrypted, wrong_identity).returncode != 0

    encrypted.write_bytes(ciphertext[:-1] + bytes([ciphertext[-1] ^ 1]))
    assert restore(encrypted).returncode != 0
    write_bundle(bundle, dump, fault="manifest")
    encrypted.write_bytes(encrypt(bundle))
    assert restore(encrypted).returncode != 0

    parts = tmp_path / "parts"
    parts.mkdir()
    first, second, third = (parts / f"bundle.tar.gz.age.part{i:03}" for i in range(1, 4))
    first.write_bytes(ciphertext[:100])
    third.write_bytes(ciphertext[200:])
    assert restore(first).returncode != 0
    second.write_bytes(ciphertext[100:200])
    third.unlink()
    assert restore(first).returncode != 0
    third.write_bytes(ciphertext[200:])
    with postgres.connect() as conn:
        assert conn.scalar(text("SELECT content FROM recovery_sample")) == "live"
    assert (uploads / "old.txt").read_text() == "live upload"
    assert not trace.exists()

    result = restore(first, backup_identity, "--dry-run")
    assert result.returncode == 0, result.stdout + result.stderr
    assert not trace.exists()

    result = restore(first, STUB_FAIL_UPLOAD="1")
    assert result.returncode != 0
    assert state.read_text() == ""
    assert (data / ".restore-in-progress").is_dir()
    assert (uploads / "old.txt").exists()
    blocked = subprocess.run(
        ["sh", ROOT / "scripts/entrypoint.sh", "true"],
        env=env, capture_output=True, text=True, timeout=5,
    )
    assert "Restore incomplete" in blocked.stderr

    result = restore(first, backup_identity, "--resume")
    assert result.returncode == 0, result.stdout + result.stderr
    assert trace.read_text().splitlines() == [
        "stop web_blue web_green web", "restore-db", "restore-uploads",
        "restore-db", "restore-uploads", "start web_blue web_green web",
    ]
    assert not (data / ".restore-in-progress").exists()
    with postgres.connect() as conn:
        assert conn.scalar(text("SELECT content FROM recovery_sample")) == "from backup"
    assert (uploads / "report.txt").read_bytes() == b"synthetic upload"
    assert not (uploads / "old.txt").exists()


def test_shell_delivery_without_recipient_preserves_local_backup(postgres, compose_stub, tmp_path):
    env, _, uploads, _, trace = compose_stub
    (uploads / "file.txt").write_text("synthetic upload")
    TelegramBackupSettings.__table__.create(postgres)
    with Session(postgres) as db:
        backup.update_telegram_settings(db, enabled=True, chat_id="1", new_bot_token="synthetic")
    backup_dir = tmp_path / "backup"
    result = subprocess.run(
        ["bash", ROOT / "scripts/backup.sh", "--backup-dir", backup_dir, "--no-encrypt"],
        cwd=ROOT, env=env, capture_output=True, text=True, timeout=90,
    )
    assert result.returncode != 0
    assert "Configure a valid BACKUP_AGE_RECIPIENT" in result.stdout, result.stdout + result.stderr
    assert "local backup remains" in result.stderr
    assert trace.read_text().splitlines() == ["age-stdin"]
    archive, = backup_dir.glob("*.tar.gz")
    verify_bundle(archive, tmp_path / "verified-local")
