import json
import os
import shutil
import socket
import stat
import subprocess
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _reserve_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


class _HealthHandler(BaseHTTPRequestHandler):
    routes: dict[int, list[int]] = {}
    lock = threading.Lock()

    def log_message(self, format, *args):
        return

    def do_GET(self):
        port = self.server.server_port
        with self.lock:
            seq = self.routes.get(port, [200])
            code = seq.pop(0) if len(seq) > 1 else seq[0]
        body = json.dumps({"status": "ready" if code == 200 else "not_ready"}).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class _DockerHarness:
    def __init__(self, tmpdir: Path):
        self.root = tmpdir
        self.project = tmpdir / "project"
        self.scripts_dir = self.project / "scripts"
        self.scripts_dir.mkdir(parents=True)
        self.bin_dir = tmpdir / "bin"
        self.bin_dir.mkdir()
        self.data_dir = tmpdir / "app_data"
        self.data_dir.mkdir()
        self.upload_dir = tmpdir / "uploads"
        self.upload_dir.mkdir()
        self.backups_dir = self.project / "backups"
        self.backups_dir.mkdir()
        self.nginx_dir = tmpdir / "nginx"
        self.nginx_dir.mkdir()
        self.upstream_file = self.nginx_dir / "valhalla-upstream.conf"
        self.compose_file = self.project / "docker-compose.yml"
        self.compose_file.write_text("services:\n  web_blue: {}\n  web_green: {}\n", encoding="utf-8")
        self.env_file = self.project / ".env"
        self.env_file.write_text("POSTGRES_USER=postgres\nPOSTGRES_DB=valhalla_db\n", encoding="utf-8")

        shutil.copy2(ROOT / "scripts" / "manage.sh", self.scripts_dir / "manage.sh")
        shutil.copy2(ROOT / "scripts" / "setup.sh", self.scripts_dir / "setup.sh")
        for name in (".gitignore", ".env.example"):
            shutil.copy2(ROOT / name, self.project / name)
        shutil.copy2(ROOT / "scripts" / "entrypoint.sh", self.scripts_dir / "entrypoint.sh")
        (self.scripts_dir / "manage.sh").chmod(0o755)
        (self.scripts_dir / "entrypoint.sh").chmod(0o755)

        self.blue_port = _reserve_port()
        self.green_port = _reserve_port()
        self.servers = [
            ThreadingHTTPServer(("127.0.0.1", self.blue_port), _HealthHandler),
            ThreadingHTTPServer(("127.0.0.1", self.green_port), _HealthHandler),
        ]
        self.threads = [threading.Thread(target=s.serve_forever, daemon=True) for s in self.servers]
        for t in self.threads:
            t.start()

        with _HealthHandler.lock:
            _HealthHandler.routes[self.blue_port] = [200]
            _HealthHandler.routes[self.green_port] = [200]

        self.state_file = tmpdir / "docker_state.json"
        self.trace_file = tmpdir / "docker_trace.log"
        self.write_state(
            {
                "running": ["web_blue"],
                "current_tag_id": "sha256:img_v1",
                "images": ["sha256:img_v1"],
                "next_build_id": "sha256:img_v2",
                "db_rev": "rev1",
                "image_heads": {
                    "sha256:img_v1": "rev1",
                    "sha256:img_v2": "rev2",
                },
                "pending_count": 1,
                "plan_status": "behind",
                "has_destructive": "false",
                "migration_exit": 0,
                "migration_post_rev": "rev2",
                "backup_exit": 0,
                "backup_empty": False,
                "nginx_fail_test": False,
                "container_states": {},
                "block_alembic_seconds": 0,
            }
        )
        (self.project / ".active_slot").write_text("blue\n", encoding="utf-8")
        self.upstream_file.write_text(
            f"upstream valhalla_backend {{\n    server 127.0.0.1:{self.blue_port};\n    keepalive 32;\n}}\n",
            encoding="utf-8",
        )

        self._write_stubs()

    def write_state(self, state: dict) -> None:
        self.state_file.write_text(json.dumps(state, indent=2), encoding="utf-8")

    def read_state(self) -> dict:
        return json.loads(self.state_file.read_text(encoding="utf-8"))

    def update_state(self, **updates) -> None:
        state = self.read_state()
        state.update(updates)
        self.write_state(state)

    def read_trace(self) -> list[str]:
        if not self.trace_file.exists():
            return []
        return [line for line in self.trace_file.read_text(encoding="utf-8").splitlines() if line.strip()]

    def close(self) -> None:
        for srv in self.servers:
            srv.shutdown()
            srv.server_close()

    def env(self, **extra) -> dict[str, str]:
        base = {
            **os.environ,
            "PATH": f"{self.bin_dir}:{os.environ.get('PATH', '')}",
            "BLUE_PORT": str(self.blue_port),
            "GREEN_PORT": str(self.green_port),
            "NGINX_UPSTREAM_FILE": str(self.upstream_file),
            "NGINX_USE_SUDO": "0",
            "HEALTH_WAIT_SECONDS": "6",
            "HEALTH_CONSECUTIVE_SUCCESSES": "2",
            "HEALTH_POLL_INTERVAL": "0.1",
            "DATA_DIR": str(self.data_dir),
            "UPLOAD_DIR": str(self.upload_dir),
            "STUB_STATE_FILE": str(self.state_file),
            "STUB_TRACE_FILE": str(self.trace_file),
            "STUB_DATA_DIR": str(self.data_dir),
            "STUB_BACKUP_DIR": str(self.backups_dir),
        }
        base.update(extra)
        return base

    def run_manage(self, *args: str, **env_extra) -> subprocess.CompletedProcess:
        return subprocess.run(
            ["bash", str(self.scripts_dir / "manage.sh"), *args],
            cwd=self.project,
            env=self.env(**env_extra),
            capture_output=True,
            text=True,
            timeout=30,
        )

    def run_setup(self, answers=""):
        return subprocess.run(
            ["bash", str(self.scripts_dir / "setup.sh")], cwd=self.project,
            input=answers, env=self.env(), capture_output=True, text=True, timeout=30,
        )

    def _write_stubs(self) -> None:
        docker_stub = self.bin_dir / "docker"
        docker_stub.write_text(
            """#!/usr/bin/env python3
import json
import os
import shutil
import sys
import time
from pathlib import Path

state_path = Path(os.environ["STUB_STATE_FILE"])
trace_path = Path(os.environ["STUB_TRACE_FILE"])
data_dir = Path(os.environ["STUB_DATA_DIR"])

def load_state():
    return json.loads(state_path.read_text(encoding="utf-8"))

def save_state(s):
    state_path.write_text(json.dumps(s, indent=2), encoding="utf-8")

def log_trace(msg):
    with trace_path.open("a", encoding="utf-8") as f:
        f.write(msg + "\\n")

argv = sys.argv[1:]
if not argv:
    sys.exit(1)

# Top-level docker commands
if argv[0] == "image" and len(argv) >= 2 and argv[1] == "inspect":
    s = load_state()
    fmt = None
    target = argv[-1]
    if "-f" in argv:
        fmt = argv[argv.index("-f") + 1]
    if target == "valhalla-tutor-web:latest":
        img = s["current_tag_id"]
    elif target in s["images"]:
        img = target
    else:
        sys.exit(1)
    if fmt == "{{.Id}}":
        print(img)
    sys.exit(0)

if argv[0] == "tag":
    s = load_state()
    src, dst = argv[1], argv[2]
    if src not in s["images"]:
        sys.exit(1)
    if dst == "valhalla-tutor-web:latest":
        s["current_tag_id"] = src
        save_state(s)
    log_trace(f"docker tag {src} {dst}")
    sys.exit(0)

if argv[0] == "inspect":
    s = load_state()
    target = argv[-1]
    cstate = s.get("container_states", {}).get(target, "running")
    print(cstate)
    sys.exit(0)

if argv[0] != "compose":
    sys.exit(0)

args = argv[1:]
while args and args[0] in ("--project-directory", "--env-file", "-f", "--profile"):
    args = args[2:]

if not args:
    sys.exit(1)

cmd = args[0]
rest = args[1:]

if cmd == "version":
    print("Docker Compose version v2.24.0")
    sys.exit(0)

if cmd == "config":
    print("web_blue\\nweb_green\\nweb")
    sys.exit(0)

if cmd == "ps":
    s = load_state()
    for svc in s["running"]:
        print(svc)
    sys.exit(0)

if cmd == "build":
    s = load_state()
    new_id = s["next_build_id"]
    if new_id not in s["images"]:
        s["images"].append(new_id)
    s["current_tag_id"] = new_id
    save_state(s)
    log_trace(f"compose build {' '.join(rest)} -> {new_id}")
    sys.exit(0)

if cmd == "up":
    s = load_state()
    svc = rest[-1]
    if svc not in s["running"]:
        s["running"].append(svc)
    save_state(s)
    log_trace(f"compose up {svc} tag={s['current_tag_id']}")
    sys.exit(0)

if cmd == "stop":
    s = load_state()
    svc = rest[-1]
    s["running"] = [x for x in s["running"] if x != svc]
    save_state(s)
    log_trace(f"compose stop {svc}")
    sys.exit(0)

if cmd == "rm":
    svc = rest[-1]
    log_trace(f"compose rm {svc}")
    sys.exit(0)

if cmd == "logs":
    print("stub container log line")
    sys.exit(0)

if cmd in ("run", "exec"):
    s = load_state()
    # Extract service and inner command
    flags_with_val = {"--entrypoint", "-e", "-u", "--user", "-w", "--workdir"}
    i = 0
    saw_entrypoint = False
    while i < len(rest):
        tok = rest[i]
        if tok in flags_with_val:
            if tok == "--entrypoint":
                saw_entrypoint = True
            i += 2
        elif tok.startswith("-"):
            i += 1
        else:
            break
    svc = rest[i]
    inner = rest[i + 1:]
    joined = " ".join(inner)

    if inner[:2] == ["alembic", "upgrade"]:
        delay = float(s.get("block_alembic_seconds", 0) or 0)
        if delay > 0:
            time.sleep(delay)
        log_trace(f"alembic_upgrade svc={svc} entrypoint_overridden={saw_entrypoint} running={','.join(s['running'])}")
        rc = int(s.get("migration_exit", 0))
        if rc == 0:
            s["db_rev"] = s["image_heads"].get(s["current_tag_id"], "rev2")
            s["pending_count"] = 0
            s["plan_status"] = "ok"
            save_state(s)
        else:
            post_rev = s.get("migration_post_rev", s["db_rev"])
            s["db_rev"] = post_rev
            save_state(s)
        sys.exit(rc)

    if inner[:2] == ["alembic", "downgrade"]:
        log_trace("FORBIDDEN_DOWNGRADE")
        sys.exit(99)

    if inner[:1] == ["sh"] and len(inner) >= 3 and inner[1] == "-eu":
        # Run marker scripts directly against STUB_DATA_DIR
        script = inner[3]
        script_args = inner[4:]
        env = {**os.environ, "DATA_DIR": str(data_dir)}
        proc = __import__("subprocess").run(["sh", "-eu", "-c", script, "sh", *script_args], env=env)
        sys.exit(proc.returncode)

    if inner[:3] == ["python", "-m", "app.cli"]:
        sub = inner[3] if len(inner) > 3 else ""
        if sub == "migration-plan":
            cur = s["db_rev"]
            exp = s["image_heads"].get(s["current_tag_id"], "rev2")
            if cur == exp:
                print(f"status=ok\\ncompatible=true\\ncurrent_revisions={cur}\\nexpected_heads={exp}\\npending_count=0\\npending_revisions=none\\nhas_destructive=false\\ndestructive_revisions=none")
                sys.exit(0)
            status = s.get("plan_status", "behind")
            pending = int(s.get("pending_count", 1))
            dest = s.get("has_destructive", "false")
            print(f"status={status}\\ncompatible=false\\ncurrent_revisions={cur}\\nexpected_heads={exp}\\npending_count={pending}\\npending_revisions={exp}\\nhas_destructive={dest}\\ndestructive_revisions=none")
            sys.exit(2 if status in ("ahead", "diverged") else 0)
        if sub == "check-schema":
            cur = s["db_rev"]
            exp = s["image_heads"].get(s["current_tag_id"], "rev2")
            log_trace(f"check-schema tag={s['current_tag_id']} cur={cur} exp={exp}")
            if cur != exp:
                print(f"ERROR: schema mismatch cur={cur} exp={exp}", file=sys.stderr)
                sys.exit(1)
            print("status=ok")
            sys.exit(0)

    if inner[:2] == ["python", "-c"]:
        code = inner[2]
        if "provision_tutor" in code:
            log_trace(f"provision tutor {svc}")
        if "get_effective_db_info" in code and "info.mode == 'external'" in code:
            sys.exit(1)
        if "rollback_check" in code:
            cur = s["db_rev"]
            exp = s["image_heads"].get(s["current_tag_id"], "rev2")
            log_trace(f"rollback-schema-check tag={s['current_tag_id']} cur={cur} exp={exp}")
            sys.exit(0 if cur == exp else 1)
        sys.exit(0)

    sys.exit(0)

sys.exit(0)
""",
            encoding="utf-8",
        )
        docker_stub.chmod(0o755)

        nginx_stub = self.bin_dir / "nginx"
        nginx_stub.write_text(
            """#!/usr/bin/env python3
import json, os, sys
from pathlib import Path
s = json.loads(Path(os.environ["STUB_STATE_FILE"]).read_text(encoding="utf-8"))
with Path(os.environ["STUB_TRACE_FILE"]).open("a", encoding="utf-8") as f:
    f.write("nginx " + " ".join(sys.argv[1:]) + "\\n")
if sys.argv[1:] == ["-t"] and s.get("nginx_fail_test"):
    sys.exit(1)
if sys.argv[1:] == ["-s", "reload"] and s.get("nginx_fail_reload"):
    sys.exit(1)
sys.exit(0)
""",
            encoding="utf-8",
        )
        nginx_stub.chmod(0o755)

        backup_stub = self.scripts_dir / "backup.sh"
        backup_stub.write_text(
            """#!/usr/bin/env bash
set -euo pipefail
python3 - "$@" <<'PY'
import json, os, sys
from pathlib import Path
s = json.loads(Path(os.environ["STUB_STATE_FILE"]).read_text(encoding="utf-8"))
with Path(os.environ["STUB_TRACE_FILE"]).open("a", encoding="utf-8") as f:
    f.write(f"backup running={','.join(s['running'])} args={' '.join(sys.argv[1:])}\\n")
rc = int(s.get("backup_exit", 0))
if rc != 0:
    print("Backup failed", file=sys.stderr)
    sys.exit(rc)
archive = Path(os.environ["STUB_BACKUP_DIR"]) / "valhalla_backup_test.tar.gz"
archive.write_bytes(b"" if s.get("backup_empty") else b"verified-backup-bytes")
print(f"Backup created and verified: {archive}")
PY
""",
            encoding="utf-8",
        )
        backup_stub.chmod(0o755)

        if shutil.which("curl") is None:
            curl_stub = self.bin_dir / "curl"
            curl_stub.write_text(
                """#!/usr/bin/env python3
import sys, urllib.request, urllib.error
url = sys.argv[-1]
try:
    with urllib.request.urlopen(url, timeout=3) as resp:
        code = resp.status
except urllib.error.HTTPError as exc:
    code = exc.code
except Exception:
    code = 0
if "-w" in sys.argv:
    sys.stdout.write(f"{code:03d}")
sys.exit(0 if "-w" in sys.argv or code == 200 else 1)
""",
                encoding="utf-8",
            )
            curl_stub.chmod(0o755)


@unittest.skipUnless(os.name == "posix" and shutil.which("bash") and shutil.which("flock"), "POSIX bash + flock required")
class DeploymentScriptsTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.h = _DockerHarness(Path(self._tmp.name))

    def tearDown(self):
        self.h.close()
        self._tmp.cleanup()

    @unittest.skipUnless(shutil.which("git"), "Git required")
    def test_default_update_ignores_only_runtime_state(self):
        project, git = self.h.project, shutil.which("git")
        subprocess.run([git, "init", "-q"], cwd=project, check=True)
        # Exclude only harness inputs. Real git status checks the runtime files.
        (project / ".git/info/exclude").write_text(
            "/scripts/\n/docker-compose.yml\n/.gitignore\n/.env.example\n"
        )
        wrapper = self.h.bin_dir / "git"
        wrapper.write_text(
            '#!/bin/sh\nif [ "$3" = pull ] && [ "$4" = --ff-only ]; then\n'
            '  echo pull >> "$STUB_TRACE_FILE"\n  exit 0\nfi\n'
            f'exec "{git}" "$@"\n'
        )
        wrapper.chmod(0o755)
        for name in (".env.bak.123456", ".env.tmp.123456", ".previous_web_image", ".last_deploy_backup"):
            (project / name).touch()
        res = self.h.run_manage("update")
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertEqual(subprocess.check_output([git, "status", "--porcelain"], cwd=project), b"")
        (project / "admin-change.txt").write_text("keep")
        for staged in (False, True):
            if staged:
                subprocess.run([git, "add", "admin-change.txt"], cwd=project, check=True)
            res = self.h.run_manage("update")
            self.assertNotEqual(res.returncode, 0)
            self.assertIn("Uncommitted local changes", res.stderr)
        self.assertEqual(self.h.read_trace().count("pull"), 1)

    def test_initial_setup_and_repeat(self):
        self.h.env_file.unlink()
        self.h.upstream_file.unlink()
        active = self.h.project / ".active_slot"
        active.unlink()
        self.h.update_state(running=[], db_rev="none", plan_status="uninitialized")
        res = self.h.run_setup("\n" * 9 + "SyntheticPass123!\n" * 2)
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        config = self.h.env_file.read_bytes()
        self.assertIn(b"PUBLIC_BASE_URL=", config)
        self.assertIn(b"BACKUP_AGE_RECIPIENT=", config)
        self.assertNotIn(b"replace_with_strong", config)
        self.assertEqual(stat.S_IMODE(self.h.env_file.stat().st_mode), 0o600)
        self.assertEqual(active.read_text().strip(), "blue")
        self.assertIn(f"127.0.0.1:{self.h.blue_port};", self.h.upstream_file.read_text())
        res = self.h.run_setup()
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertEqual(config, self.h.env_file.read_bytes())
        trace = self.h.read_trace()
        self.assertEqual(sum(line.startswith("alembic_upgrade") for line in trace), 1)
        self.assertEqual(sum(line.startswith("compose up web") for line in trace), 1)
        self.assertEqual(trace.count("provision tutor web_blue"), 1)
        self.assertLess(trace.index("nginx -t"), trace.index("nginx -s reload"))

    def test_repeat_setup_preserves_external_config_and_green(self):
        self.h.update_state(running=["web_green"])
        self.h.env_file.write_text(
            "DATABASE_URL='postgresql://test:synthetic@db.invalid/tutor?sslmode=require'\n"
            "SECRET_KEY='synthetic-key-for-repeated-setup-123456'\n"
            "BACKUP_ENCRYPTION_KEY='a$quoted#key=123'\nPUBLIC_BASE_URL=https://example.invalid\n"
            "BACKUP_AGE_RECIPIENT=age1synthetic\nCUSTOM_SETTING='keep this'\n"
        )
        config = self.h.env_file.read_bytes()
        res = self.h.run_setup()
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertEqual(config, self.h.env_file.read_bytes())
        self.assertEqual((self.h.project / ".active_slot").read_text().strip(), "green")
        self.assertIn(f"127.0.0.1:{self.h.green_port};", self.h.upstream_file.read_text())
        self.assertFalse(any(line.startswith(("compose up", "compose build", "alembic_upgrade", "provision"))
                             for line in self.h.read_trace()))

    def test_setup_retains_upstream_and_slot_on_nginx_failure(self):
        self.h.env_file.write_text("POSTGRES_PASSWORD=synthetic\nSECRET_KEY=" + "a" * 40 + "\n")
        original = self.h.upstream_file.read_bytes()
        for check in (True, False):
            self.h.update_state(running=["web_green"], nginx_fail_test=check, nginx_fail_reload=not check)
            res = self.h.run_setup()
            self.assertNotEqual(res.returncode, 0)
            self.assertIn("reverted upstream", res.stderr)
            self.assertEqual(original, self.h.upstream_file.read_bytes())
            self.assertEqual((self.h.project / ".active_slot").read_text().strip(), "blue")

    def test_setup_completes_template_without_replacing_custom_settings(self):
        template = (self.h.project / ".env.example").read_text()
        custom = (
            "SECRET_KEY=" + "s" * 64 + "\nBACKUP_ENCRYPTION_KEY='keep$backup=key'\n"
            "PUBLIC_BASE_URL=https://example.invalid\nBACKUP_AGE_RECIPIENT=age1fake\n"
            "CUSTOM_OPTION='keep this too'\n"
        )
        replaced = {line.split("=")[0] for line in custom.splitlines()}
        original = "".join(line for line in template.splitlines(True) if line.split("=")[0] not in replaced) + custom
        self.h.env_file.write_text(original)
        self.h.update_state(running=[], db_rev="none", plan_status="uninitialized")
        res = self.h.run_setup("\n" * 9 + "SyntheticPass123!\n" * 2)
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        config = self.h.env_file.read_text()
        self.assertIn(custom, config)
        self.assertEqual(config.count("\nSECRET_KEY="), 1)
        backup, = self.h.project.glob(".env.bak.*")
        self.assertEqual(backup.read_text(), original)
        self.assertEqual(stat.S_IMODE(backup.stat().st_mode), 0o600)

    def test_setup_refuses_pending_upgrade_or_incomplete_restore(self):
        self.h.env_file.write_text("POSTGRES_PASSWORD=synthetic\nSECRET_KEY=" + "a" * 40 + "\n")
        self.h.update_state(running=[])
        res = self.h.run_setup()
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("guarded upgrade", res.stderr)
        (self.h.data_dir / ".restore-in-progress").mkdir()
        res = self.h.run_setup()
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("Incomplete restore", res.stderr)
        self.assertFalse(any(line.startswith(("alembic_upgrade", "compose up web", "nginx "))
                             for line in self.h.read_trace()))

    def test_migration_update_stops_old_slot_backs_up_migrates_once_and_switches(self):
        res = self.h.run_manage("update", "--no-pull")
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)

        trace = self.h.read_trace()
        stop_idx = trace.index("compose stop web_blue")
        backup_idx = next(i for i, line in enumerate(trace) if line.startswith("backup "))
        mig_idx = next(i for i, line in enumerate(trace) if line.startswith("alembic_upgrade "))
        up_idx = next(i for i, line in enumerate(trace) if line.startswith("compose up web_green"))
        nginx_idx = next(i for i, line in enumerate(trace) if line == "nginx -s reload")

        # Old slot stopped BEFORE backup and migration; migration runs BEFORE starting green & switching Nginx
        self.assertLess(stop_idx, backup_idx)
        self.assertLess(backup_idx, mig_idx)
        self.assertLess(mig_idx, up_idx)
        self.assertLess(up_idx, nginx_idx)

        mig_lines = [line for line in trace if line.startswith("alembic_upgrade ")]
        self.assertEqual(len(mig_lines), 1)
        self.assertIn("entrypoint_overridden=True", mig_lines[0])
        self.assertIn("running=", mig_lines[0])
        self.assertTrue(mig_lines[0].endswith("running="))

        self.assertIn(f"127.0.0.1:{self.h.green_port}", self.h.upstream_file.read_text(encoding="utf-8"))
        self.assertEqual((self.h.project / ".active_slot").read_text(encoding="utf-8").strip(), "green")
        self.assertFalse((self.h.data_dir / ".deploy-migration-in-progress").exists())

    def test_skip_backup_rejected_when_migrations_pending(self):
        res = self.h.run_manage("update", "--skip-backup", "--no-pull")
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("Refusing --skip-backup", res.stderr)
        self.assertEqual(self.h.read_state()["running"], ["web_blue"])
        self.assertEqual(self.h.read_state()["current_tag_id"], "sha256:img_v1")
        self.assertIn(f"127.0.0.1:{self.h.blue_port}", self.h.upstream_file.read_text(encoding="utf-8"))

    def test_backup_failure_aborts_before_migration_and_restores_old_slot(self):
        self.h.update_state(backup_exit=1)
        res = self.h.run_manage("update", "--no-pull")
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("Pre-migration backup failed", res.stderr)
        trace = self.h.read_trace()
        self.assertFalse(any(line.startswith("alembic_upgrade ") for line in trace))
        self.assertEqual(self.h.read_state()["running"], ["web_blue"])
        self.assertEqual(self.h.read_state()["current_tag_id"], "sha256:img_v1")

    def test_clean_migration_failure_restores_old_slot_and_clears_marker(self):
        self.h.update_state(migration_exit=1, migration_post_rev="rev1")
        res = self.h.run_manage("update", "--no-pull")
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("Database migration failed cleanly", res.stderr)
        self.assertFalse((self.h.data_dir / ".deploy-migration-in-progress").exists())
        self.assertEqual(self.h.read_state()["running"], ["web_blue"])
        self.assertEqual(self.h.read_state()["current_tag_id"], "sha256:img_v1")

    def test_partial_migration_failure_keeps_marker_and_blocks_restart(self):
        self.h.update_state(migration_exit=1, migration_post_rev="rev_partial")
        res = self.h.run_manage("update", "--no-pull")
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("potentially partial state", res.stderr)
        self.assertTrue((self.h.data_dir / ".deploy-migration-in-progress").is_dir())
        self.assertEqual(self.h.read_state()["running"], [])

        blocked = subprocess.run(
            ["sh", str(self.h.scripts_dir / "entrypoint.sh"), "true"],
            env=self.h.env(),
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.assertNotEqual(blocked.returncode, 0)
        self.assertIn("Deployment migration incomplete", blocked.stderr)

    def test_unhealthy_slot_after_migration_never_restarts_old_slot_or_downgrades(self):
        with _HealthHandler.lock:
            _HealthHandler.routes[self.h.green_port] = [503]
        res = self.h.run_manage("update", "--no-pull")
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("was NOT restarted against the migrated schema", res.stderr)

        trace = self.h.read_trace()
        self.assertNotIn("FORBIDDEN_DOWNGRADE", trace)
        self.assertFalse(any(line == "nginx -s reload" for line in trace))
        self.assertIn("compose stop web_green", trace)
        self.assertEqual(self.h.read_state()["running"], [])
        self.assertIn(f"127.0.0.1:{self.h.blue_port}", self.h.upstream_file.read_text(encoding="utf-8"))

    def test_code_only_unhealthy_slot_preserves_old_slot_and_tag(self):
        self.h.update_state(
            pending_count=0,
            plan_status="ok",
            image_heads={"sha256:img_v1": "rev1", "sha256:img_v2": "rev1"},
        )
        with _HealthHandler.lock:
            _HealthHandler.routes[self.h.green_port] = [200, 503]  # requires 2 consecutive 200s!
        res = self.h.run_manage("update", "--skip-backup", "--no-pull")
        self.assertNotEqual(res.returncode, 0)
        self.assertEqual(self.h.read_state()["running"], ["web_blue"])
        self.assertEqual(self.h.read_state()["current_tag_id"], "sha256:img_v1")
        self.assertIn(f"127.0.0.1:{self.h.blue_port}", self.h.upstream_file.read_text(encoding="utf-8"))

    def test_rollback_refuses_incompatible_schema_and_succeeds_when_compatible(self):
        # First perform a valid migration update blue(v1/rev1) -> green(v2/rev2)
        up = self.h.run_manage("update", "--no-pull")
        self.assertEqual(up.returncode, 0, up.stdout + up.stderr)

        # Rollback while DB is at rev2 and v1 expects rev1 -> MUST refuse, no downgrade, green stays active
        rb_fail = self.h.run_manage("rollback")
        self.assertNotEqual(rb_fail.returncode, 0)
        self.assertIn("Refusing rollback: database schema is incompatible", rb_fail.stderr)
        trace = self.h.read_trace()
        self.assertNotIn("FORBIDDEN_DOWNGRADE", trace)
        self.assertEqual(self.h.read_state()["running"], ["web_green"])
        self.assertEqual(self.h.read_state()["current_tag_id"], "sha256:img_v2")
        self.assertIn(f"127.0.0.1:{self.h.green_port}", self.h.upstream_file.read_text(encoding="utf-8"))

        # Simulate operator restoring DB back to rev1 -> rollback to blue(v1) now succeeds
        self.h.update_state(db_rev="rev1")
        rb_ok = self.h.run_manage("rollback")
        self.assertEqual(rb_ok.returncode, 0, rb_ok.stdout + rb_ok.stderr)
        self.assertEqual(self.h.read_state()["running"], ["web_blue"])
        self.assertIn(f"127.0.0.1:{self.h.blue_port}", self.h.upstream_file.read_text(encoding="utf-8"))

    def test_concurrent_deploy_lock_blocks_second_manage_invocation(self):
        self.h.update_state(block_alembic_seconds=2.5)
        proc1 = subprocess.Popen(
            ["bash", str(self.h.scripts_dir / "manage.sh"), "update", "--no-pull"],
            cwd=self.h.project,
            env=self.h.env(),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            time.sleep(0.5)
            proc2 = self.h.run_manage("update", "--no-pull")
            self.assertNotEqual(proc2.returncode, 0)
            self.assertIn("Another deployment or lifecycle operation is already in progress", proc2.stderr)
        finally:
            out1, err1 = proc1.communicate(timeout=30)
        self.assertEqual(proc1.returncode, 0, out1 + err1)

    def test_entrypoint_enforces_markers_auto_migrate_false_and_schema_check(self):
        # Create dummy python/alembic in bin_dir to observe exact entrypoint calls
        probe_log = self.h.root / "entry_probe.log"
        py_stub = self.h.bin_dir / "python"
        py_stub.write_text(
            f"""#!/usr/bin/env python3
import os, sys
from pathlib import Path
with Path({str(probe_log)!r}).open("a") as f:
    f.write("python " + " ".join(sys.argv[1:]) + f" AUTO_MIGRATE={{os.environ.get('AUTO_MIGRATE')}}\\n")
if sys.argv[1:3] == ["-m", "app.cli"] and sys.argv[3:4] == ["check-schema"]:
    sys.exit(int(os.environ.get("ENTRY_CHECK_SCHEMA_RC", "0")))
sys.exit(0)
""",
            encoding="utf-8",
        )
        py_stub.chmod(0o755)
        alembic_stub = self.h.bin_dir / "alembic"
        alembic_stub.write_text(
            f"""#!/usr/bin/env python3
from pathlib import Path
import sys
with Path({str(probe_log)!r}).open("a") as f:
    f.write("alembic " + " ".join(sys.argv[1:]) + "\\n")
sys.exit(0)
""",
            encoding="utf-8",
        )
        alembic_stub.chmod(0o755)

        # Incompatible schema blocks startup
        bad = subprocess.run(
            ["sh", str(self.h.scripts_dir / "entrypoint.sh"), "true"],
            env=self.h.env(ENTRY_CHECK_SCHEMA_RC="1"),
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.assertNotEqual(bad.returncode, 0)

        probe_log.unlink(missing_ok=True)
        # Normal startup with AUTO_MIGRATE unset -> does NOT run alembic, DOES run check-schema
        ok = subprocess.run(
            ["sh", str(self.h.scripts_dir / "entrypoint.sh"), "true"],
            env=self.h.env(ENTRY_CHECK_SCHEMA_RC="0"),
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.assertEqual(ok.returncode, 0, ok.stdout + ok.stderr)
        lines = probe_log.read_text(encoding="utf-8").splitlines()
        self.assertFalse(any(line.startswith("alembic ") for line in lines))
        self.assertTrue(any("-m app.cli check-schema" in line for line in lines))
