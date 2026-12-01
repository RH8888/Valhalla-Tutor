from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import threading
from typing import Callable, Dict, List, Optional, Tuple

from sqlalchemy.engine.url import URL, make_url

from app.core.config import settings
from app.core.crypto import decrypt_secret, encrypt_secret
from app.core.timezone import now_utc

RUNTIME_DB_FILENAME = "db_runtime.enc"
MIGRATION_LOCK_FILENAME = "db_migration.lock"
MIGRATION_MUTEX_FILENAME = "db_migration.mutex"
VALID_SSL_MODES = ("disable", "allow", "prefer", "require", "verify-ca", "verify-full")
MIN_POSTGRES_MAJOR = 15
MAX_SUPPORTED_POSTGRES_MAJOR = 19
_PGDG_BIN_ROOT = Path("/usr/lib/postgresql")
_PGDG_PATH_MAJOR_RE = re.compile(r"[/\\]postgresql[/\\](\d+)[/\\]bin[/\\]")
_PG_VERSION_MAJOR_RE = re.compile(r"\b(\d+)(?:\.\d+)?\b")
_LOCAL_HOSTS = {"db", "localhost", "127.0.0.1", "::1"}

_stat_lock = threading.Lock()
_stat_cache: Optional[Tuple[Tuple[str, int, int, int], int]] = None


@dataclass(frozen=True)
class RuntimeDbConfig:
    host: str
    port: int
    dbname: str
    user: str
    password: str
    sslmode: str
    generation: int
    updated_at: str


@dataclass(frozen=True)
class EffectiveDbInfo:
    source: str  # "runtime_override" | "env"
    mode: str  # "local" | "external"
    host: str
    port: int
    dbname: str
    user: str
    sslmode: str
    generation: int
    updated_at: Optional[str] = None
    url: Optional[str] = None
    password: Optional[str] = None


def get_data_dir() -> Path:
    return Path(settings.DATA_DIR)


def get_runtime_config_path() -> Path:
    return get_data_dir() / RUNTIME_DB_FILENAME


def get_migration_lock_path() -> Path:
    return get_data_dir() / MIGRATION_LOCK_FILENAME


def get_migration_mutex_path() -> Path:
    return get_data_dir() / MIGRATION_MUTEX_FILENAME


def _runtime_encryption_secret() -> str:
    key = (settings.SECRET_KEY or "").strip() or (settings.BACKUP_ENCRYPTION_KEY or "").strip()
    if not key:
        raise RuntimeError("Neither SECRET_KEY nor BACKUP_ENCRYPTION_KEY is configured.")
    return key


def _decrypt_runtime_payload(blob: str) -> str:
    candidates = []
    if (settings.SECRET_KEY or "").strip():
        candidates.append(settings.SECRET_KEY.strip())
    if (settings.BACKUP_ENCRYPTION_KEY or "").strip():
        candidates.append(settings.BACKUP_ENCRYPTION_KEY.strip())
    last_exc: Optional[Exception] = None
    for candidate in candidates:
        try:
            return decrypt_secret(blob, secret_key=candidate)
        except Exception as exc:
            last_exc = exc
    raise ValueError(f"Unable to decrypt runtime DB config: {last_exc}")


def load_runtime_db_config() -> Optional[RuntimeDbConfig]:
    """Read and decrypt the runtime database override file if it exists."""
    path = get_runtime_config_path()
    if not path.exists():
        return None
    blob = path.read_text(encoding="utf-8").strip()
    if not blob:
        return None
    raw_json = _decrypt_runtime_payload(blob)
    data = json.loads(raw_json)
    if not isinstance(data, dict):
        raise ValueError("Invalid runtime DB config payload.")

    host = str(data.get("host") or "").strip()
    port = int(data.get("port") or 5432)
    dbname = str(data.get("dbname") or "").strip()
    user = str(data.get("user") or "").strip()
    password = str(data.get("password") or "")
    sslmode = str(data.get("sslmode") or "prefer").strip().lower()
    if sslmode not in VALID_SSL_MODES:
        sslmode = "prefer"
    generation = int(data.get("generation") or 1)
    updated_at = str(data.get("updated_at") or "")
    if not host or not dbname or not user:
        raise ValueError("Incomplete runtime DB config payload.")

    return RuntimeDbConfig(
        host=host,
        port=port,
        dbname=dbname,
        user=user,
        password=password,
        sslmode=sslmode,
        generation=generation,
        updated_at=updated_at,
    )


def get_runtime_generation() -> int:
    """Return the active runtime override generation (0 when using .env defaults)."""
    global _stat_cache
    path = get_runtime_config_path()
    try:
        st = path.stat()
    except FileNotFoundError:
        with _stat_lock:
            _stat_cache = None
        return 0

    sig = (str(path), int(st.st_ino), int(st.st_mtime_ns), int(st.st_size))
    with _stat_lock:
        if _stat_cache is not None and _stat_cache[0] == sig:
            return _stat_cache[1]

    cfg = load_runtime_db_config()
    gen = cfg.generation if cfg is not None else 0
    with _stat_lock:
        _stat_cache = (sig, gen)
    return gen


def build_postgres_url(
    *,
    host: str,
    port: int,
    dbname: str,
    user: str,
    password: str,
    sslmode: Optional[str] = None,
) -> str:
    """Construct a properly escaped SQLAlchemy postgresql+psycopg2 URL."""
    query = {"sslmode": sslmode} if sslmode else {}
    url_obj = URL.create(
        drivername="postgresql+psycopg2",
        username=user,
        password=password,
        host=host,
        port=int(port),
        database=dbname,
        query=query,
    )
    return url_obj.render_as_string(hide_password=False)


def save_runtime_db_config(
    *,
    host: str,
    port: int,
    dbname: str,
    user: str,
    password: str,
    sslmode: str = "require",
) -> RuntimeDbConfig:
    """Atomically write an encrypted runtime DB override with incremented generation and 0600 perms."""
    global _stat_cache
    data_dir = get_data_dir()
    data_dir.mkdir(parents=True, exist_ok=True)
    target_path = get_runtime_config_path()

    current_gen = 0
    try:
        existing = load_runtime_db_config()
        if existing is not None:
            current_gen = existing.generation
    except Exception:
        current_gen = 0

    next_gen = current_gen + 1
    clean_ssl = (sslmode or "require").strip().lower()
    if clean_ssl not in VALID_SSL_MODES:
        raise ValueError(f"Unsupported SSL mode: {sslmode}")

    updated_at = now_utc().isoformat()
    payload = {
        "host": host.strip(),
        "port": int(port),
        "dbname": dbname.strip(),
        "user": user.strip(),
        "password": password,
        "sslmode": clean_ssl,
        "generation": next_gen,
        "updated_at": updated_at,
    }
    encrypted = encrypt_secret(
        json.dumps(payload, separators=(",", ":")),
        secret_key=_runtime_encryption_secret(),
    )

    fd, tmp_name = tempfile.mkstemp(prefix=".db_runtime_", suffix=".tmp", dir=str(data_dir))
    tmp_path = Path(tmp_name)
    try:
        try:
            os.chmod(tmp_path, 0o600)
        except OSError:
            pass
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(encrypted + "\n")
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, target_path)
        try:
            os.chmod(target_path, 0o600)
        except OSError:
            pass
    except Exception:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass
        raise

    with _stat_lock:
        _stat_cache = None

    return RuntimeDbConfig(
        host=payload["host"],
        port=payload["port"],
        dbname=payload["dbname"],
        user=payload["user"],
        password=payload["password"],
        sslmode=clean_ssl,
        generation=next_gen,
        updated_at=updated_at,
    )


def get_effective_database_url() -> str:
    """Resolve effective database URL: (1) runtime override file if present, (2) .env config."""
    cfg = load_runtime_db_config()
    if cfg is not None:
        return build_postgres_url(
            host=cfg.host,
            port=cfg.port,
            dbname=cfg.dbname,
            user=cfg.user,
            password=cfg.password,
            sslmode=cfg.sslmode,
        )
    return settings.sync_database_url


def get_env_db_info(*, include_secrets: bool = False) -> EffectiveDbInfo:
    """Return structured .env database metadata ignoring runtime overrides (secrets omitted unless requested)."""
    raw_url = settings.sync_database_url
    parsed = make_url(raw_url)
    host = (parsed.host or "").strip() or "localhost"
    port = int(parsed.port or 5432)
    dbname = (parsed.database or "").strip()
    user = (parsed.username or "").strip()
    sslmode = str(parsed.query.get("sslmode") or "prefer").strip().lower()
    if sslmode not in VALID_SSL_MODES:
        sslmode = "prefer"
    mode = "local" if host.lower() in _LOCAL_HOSTS else "external"

    return EffectiveDbInfo(
        source="env",
        mode=mode,
        host=host,
        port=port,
        dbname=dbname,
        user=user,
        sslmode=sslmode,
        generation=0,
        updated_at=None,
        url=raw_url if include_secrets else None,
        password=parsed.password if include_secrets else None,
    )


def get_effective_db_info(*, include_secrets: bool = False) -> EffectiveDbInfo:
    """Return structured active database metadata (passwords omitted unless include_secrets=True)."""
    cfg = load_runtime_db_config()
    if cfg is not None:
        host = cfg.host
        mode = "local" if host.lower() in _LOCAL_HOSTS else "external"
        url_val = (
            build_postgres_url(
                host=cfg.host,
                port=cfg.port,
                dbname=cfg.dbname,
                user=cfg.user,
                password=cfg.password,
                sslmode=cfg.sslmode,
            )
            if include_secrets
            else None
        )
        return EffectiveDbInfo(
            source="runtime_override",
            mode=mode,
            host=cfg.host,
            port=cfg.port,
            dbname=cfg.dbname,
            user=cfg.user,
            sslmode=cfg.sslmode,
            generation=cfg.generation,
            updated_at=cfg.updated_at,
            url=url_val,
            password=cfg.password if include_secrets else None,
        )

    return get_env_db_info(include_secrets=include_secrets)


def is_migration_in_progress() -> bool:
    """Return True if a live database migration maintenance lock is active."""
    return get_migration_lock_path().exists()


def write_migration_lock() -> Path:
    """Create the shared maintenance lock file atomically."""
    data_dir = get_data_dir()
    data_dir.mkdir(parents=True, exist_ok=True)
    lock_path = get_migration_lock_path()
    payload = json.dumps({"pid": os.getpid(), "started_at": now_utc().isoformat()})
    fd, tmp_name = tempfile.mkstemp(prefix=".db_lock_", suffix=".tmp", dir=str(data_dir))
    tmp_path = Path(tmp_name)
    try:
        try:
            os.chmod(tmp_path, 0o600)
        except OSError:
            pass
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(payload)
            f.flush()
        os.replace(tmp_path, lock_path)
    except Exception:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass
        raise
    return lock_path


def clear_migration_lock() -> bool:
    """Remove the shared maintenance lock file if present."""
    lock_path = get_migration_lock_path()
    if lock_path.exists():
        lock_path.unlink()
        return True
    return False


def reset_runtime_db_config() -> Tuple[bool, bool]:
    """Remove db_runtime.enc and db_migration.lock to revert to .env configuration."""
    global _stat_cache
    removed_cfg = False
    removed_lock = False
    cfg_path = get_runtime_config_path()
    if cfg_path.exists():
        cfg_path.unlink()
        removed_cfg = True
    removed_lock = clear_migration_lock()
    with _stat_lock:
        _stat_cache = None
    return removed_cfg, removed_lock


def parse_pg_tool_major(binary_path: str) -> Optional[int]:
    """Return the PostgreSQL major version of a client binary, if determinable."""
    if not binary_path:
        return None
    path_match = _PGDG_PATH_MAJOR_RE.search(binary_path)
    if path_match:
        return int(path_match.group(1))
    if not Path(binary_path).exists():
        return None
    try:
        proc = subprocess.run(
            [binary_path, "--version"],
            capture_output=True,
            text=True,
            timeout=3,
            check=False,
        )
        if proc.returncode == 0 and proc.stdout:
            ver_match = _PG_VERSION_MAJOR_RE.search(proc.stdout)
            if ver_match:
                return int(ver_match.group(1))
    except (OSError, subprocess.SubprocessError):
        return None
    return None


def discover_pg_tools(
    tool_name: str,
    *,
    which_fn: Callable[[str], Optional[str]] = shutil.which,
    pgdg_root: Optional[Path] = None,
) -> List[Tuple[int, str]]:
    """
    Discover available PostgreSQL client tool binaries as (major_version, path) sorted descending.
    Returns an empty list if the tool is missing from PATH (`which_fn(tool_name)` is None).
    """
    default_bin = which_fn(tool_name)
    if not default_bin:
        return []

    by_major: Dict[int, str] = {}
    root = pgdg_root if pgdg_root is not None else _PGDG_BIN_ROOT
    if root.is_dir():
        try:
            for entry in root.iterdir():
                if not entry.is_dir() or not entry.name.isdigit():
                    continue
                candidate = entry / "bin" / tool_name
                if candidate.is_file() and os.access(candidate, os.X_OK):
                    by_major[int(entry.name)] = str(candidate)
        except OSError:
            pass

    default_major = parse_pg_tool_major(default_bin)
    if default_major is not None and default_major not in by_major:
        by_major[default_major] = default_bin

    if not by_major:
        return [(0, default_bin)]

    return sorted(by_major.items(), key=lambda item: (item[0], item[1]), reverse=True)


def select_pg_tool_for_server(
    tool_name: str,
    server_major: Optional[int],
    *,
    which_fn: Callable[[str], Optional[str]] = shutil.which,
    pgdg_root: Optional[Path] = None,
) -> Tuple[Optional[str], Optional[int], Optional[str]]:
    """
    Choose the safest PostgreSQL client binary for talking to `server_major`.
    - For PostgreSQL <= 16: prefers v16 (or <= 16 matching >= server_major) to avoid PG 17+ `transaction_timeout` on restore.
    - For PostgreSQL >= 17 (e.g., 19): chooses the smallest installed client >= server_major (e.g., 19).
    """
    candidates = discover_pg_tools(tool_name, which_fn=which_fn, pgdg_root=pgdg_root)
    if not candidates:
        return None, None, f"{tool_name} client tool is required in the application container."

    known = sorted([item for item in candidates if item[0] > 0], key=lambda item: item[0])
    if not known:
        return candidates[0][1], None, None

    if server_major is None:
        major, path = known[-1]
        return path, major, None

    if server_major <= 16:
        safe_legacy = [item for item in known if server_major <= item[0] <= 16]
        if safe_legacy:
            major, path = safe_legacy[-1]
            return path, major, None

    ge_candidates = [item for item in known if item[0] >= server_major]
    if ge_candidates:
        major, path = ge_candidates[0]
        return path, major, None

    max_client_major = known[-1][0]
    needed = max(int(server_major), MAX_SUPPORTED_POSTGRES_MAJOR if server_major >= 17 else int(server_major))
    return (
        None,
        max_client_major,
        f"Installed {tool_name} client (PostgreSQL {max_client_major}) is older than PostgreSQL {server_major}. "
        f"Rebuild container with postgresql-client-{needed}.",
    )


def select_pg_migration_tools(
    source_major: Optional[int],
    target_major: Optional[int],
    *,
    which_fn: Callable[[str], Optional[str]] = shutil.which,
    pgdg_root: Optional[Path] = None,
) -> Tuple[Optional[str], Optional[str], Optional[str]]:
    """Select compatible (pg_dump, pg_restore) binaries for migrating source_major -> target_major."""
    if source_major is not None and target_major is not None and source_major > target_major:
        return (
            None,
            None,
            f"Migrating down from PostgreSQL {source_major} to PostgreSQL {target_major} is not supported; "
            f"target server must be PostgreSQL {source_major} or newer.",
        )

    effective_major = target_major if target_major is not None else source_major
    dump_bin, _, dump_err = select_pg_tool_for_server(
        "pg_dump",
        effective_major,
        which_fn=which_fn,
        pgdg_root=pgdg_root,
    )
    if dump_err or not dump_bin:
        return None, None, dump_err or "pg_dump client tool is required in the application container."

    restore_bin, _, restore_err = select_pg_tool_for_server(
        "pg_restore",
        effective_major,
        which_fn=which_fn,
        pgdg_root=pgdg_root,
    )
    if restore_err or not restore_bin:
        return None, None, restore_err or "pg_restore client tool is required in the application container."

    return dump_bin, restore_bin, None
