import ast
from dataclasses import dataclass
from pathlib import Path
import re
import threading
from typing import Any, List, Optional, Tuple

from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import inspect, text
from sqlalchemy.engine import Connection
from sqlalchemy.orm import Session

ALEMBIC_INI_PATH = Path(__file__).resolve().parents[2] / "alembic.ini"

_heads_cache_lock = threading.Lock()
_heads_cache: dict[Path, tuple[str, ...]] = {}

_DESTRUCTIVE_OP_METHODS = {
    "drop_table",
    "drop_column",
    "drop_constraint",
    "drop_index",
    "alter_column",
    "rename_table",
    "execute",
}

_DESTRUCTIVE_SQL_RE = re.compile(r"\b(DROP|TRUNCATE|DELETE|ALTER\s+TABLE)\b", re.IGNORECASE)
_DESTRUCTIVE_REGEX_FALLBACK_RE = re.compile(
    r"\b(?:op|batch_op)\.(drop_table|drop_column|drop_constraint|drop_index|alter_column|rename_table|execute)\b"
)


@dataclass(frozen=True)
class SchemaCompatibilityResult:
    compatible: bool
    status: str  # "ok" | "skipped" | "uninitialized" | "behind" | "ahead" | "diverged"
    current_revisions: tuple[str, ...]
    expected_heads: tuple[str, ...]
    pending_revisions: tuple[str, ...]
    destructive_revisions: tuple[str, ...]
    message: str


def clear_expected_heads_cache() -> None:
    """Clear the cached Alembic script heads (used in tests)."""
    with _heads_cache_lock:
        _heads_cache.clear()


def _load_script_directory(alembic_ini_path: Optional[Path] = None) -> ScriptDirectory:
    ini_path = (alembic_ini_path or ALEMBIC_INI_PATH).resolve()
    cfg = Config(str(ini_path))
    return ScriptDirectory.from_config(cfg)


def get_expected_alembic_heads(alembic_ini_path: Optional[Path] = None) -> tuple[str, ...]:
    """Return sorted expected Alembic head revision IDs for the repository."""
    ini_path = (alembic_ini_path or ALEMBIC_INI_PATH).resolve()
    with _heads_cache_lock:
        cached = _heads_cache.get(ini_path)
        if cached is not None:
            return cached

    sd = _load_script_directory(ini_path)
    heads = tuple(sorted(str(rev) for rev in sd.get_heads()))
    with _heads_cache_lock:
        _heads_cache[ini_path] = heads
    return heads


def _unwrap_connection(conn_or_session: Any) -> Connection:
    if isinstance(conn_or_session, Session):
        return conn_or_session.connection()
    if isinstance(conn_or_session, Connection):
        return conn_or_session
    if hasattr(conn_or_session, "connection") and callable(conn_or_session.connection):
        return conn_or_session.connection()
    return conn_or_session


def get_database_alembic_revisions(
    conn_or_session: Any,
) -> Tuple[Optional[tuple[str, ...]], Optional[str]]:
    """
    Read installed revision IDs from `alembic_version`.
    Returns `(None, None)` when the `alembic_version` table does not exist.
    """
    try:
        conn = _unwrap_connection(conn_or_session)
        if not inspect(conn).has_table("alembic_version"):
            return None, None
        rows = conn.execute(text("SELECT version_num FROM alembic_version")).fetchall()
        revs = tuple(sorted(str(r[0]).strip() for r in rows if r and r[0] and str(r[0]).strip()))
        return revs, None
    except Exception as exc:
        return None, str(exc)


def _extract_constant_str(node: ast.AST) -> Optional[str]:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.Call):
        func_name = ""
        if isinstance(node.func, ast.Attribute):
            func_name = node.func.attr
        elif isinstance(node.func, ast.Name):
            func_name = node.func.id
        if func_name == "text" and node.args:
            return _extract_constant_str(node.args[0])
    return None


def detect_destructive_operations(script_path: Path) -> List[str]:
    """
    Inspect an Alembic migration script's `upgrade()` function for potentially
    destructive or irreversible schema/data operations.
    """
    try:
        source = Path(script_path).read_text(encoding="utf-8")
    except OSError:
        return []

    found: List[str] = []

    def _record(label: str) -> None:
        if label not in found:
            found.append(label)

    try:
        tree = ast.parse(source, filename=str(script_path))
    except SyntaxError:
        for match in _DESTRUCTIVE_REGEX_FALLBACK_RE.finditer(source):
            op_name = match.group(1)
            if op_name == "execute":
                if _DESTRUCTIVE_SQL_RE.search(source):
                    _record("execute")
            else:
                _record(op_name)
        return found

    upgrade_funcs = [
        node
        for node in ast.walk(tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == "upgrade"
    ]
    targets = upgrade_funcs or [tree]

    for target in targets:
        for node in ast.walk(target):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            if not isinstance(func, ast.Attribute):
                continue
            method_name = func.attr
            if method_name not in _DESTRUCTIVE_OP_METHODS:
                continue
            if isinstance(func.value, ast.Name) and func.value.id in {"op", "batch_op"}:
                if method_name == "execute":
                    sql_text = _extract_constant_str(node.args[0]) if node.args else None
                    if sql_text is None or _DESTRUCTIVE_SQL_RE.search(sql_text):
                        _record("execute")
                else:
                    _record(method_name)

    return found


def _scan_revisions_for_destructive(
    sd: ScriptDirectory,
    revisions: tuple[str, ...],
) -> tuple[str, ...]:
    destructive: List[str] = []
    for rev_id in revisions:
        try:
            script = sd.get_revision(rev_id)
        except Exception:
            continue
        if script is not None and getattr(script, "path", None):
            if detect_destructive_operations(Path(script.path)):
                destructive.append(rev_id)
    return tuple(destructive)


def _walk_upgrade_order(sd: ScriptDirectory, lower: Any, upper: Any) -> tuple[str, ...]:
    scripts = list(sd.walk_revisions(lower, upper))
    scripts.reverse()
    seen: set[str] = set()
    ordered: List[str] = []
    for script in scripts:
        if script.revision not in seen:
            seen.add(script.revision)
            ordered.append(script.revision)
    return tuple(ordered)


def check_schema_compatibility(
    conn_or_session: Any,
    *,
    strict: bool = True,
    alembic_ini_path: Optional[Path] = None,
) -> SchemaCompatibilityResult:
    """
    Verify whether the connected database's `alembic_version` matches the code's
    expected Alembic head(s).
    """
    sd = _load_script_directory(alembic_ini_path)
    expected_heads = (
        get_expected_alembic_heads(alembic_ini_path)
        if alembic_ini_path is None
        else tuple(sorted(str(rev) for rev in sd.get_heads()))
    )
    if not strict and not isinstance(conn_or_session, (Connection, Session)):
        return SchemaCompatibilityResult(
            compatible=True,
            status="skipped",
            current_revisions=(),
            expected_heads=expected_heads,
            pending_revisions=(),
            destructive_revisions=(),
            message="Non-SQLAlchemy connection in non-strict mode.",
        )
    current_revs, db_err = get_database_alembic_revisions(conn_or_session)
    if db_err is not None:
        return SchemaCompatibilityResult(
            compatible=False,
            status="uninitialized",
            current_revisions=(),
            expected_heads=expected_heads,
            pending_revisions=(),
            destructive_revisions=(),
            message=f"Unable to read alembic_version: {db_err}",
        )

    if current_revs is None or len(current_revs) == 0:
        if current_revs is None and not strict:
            return SchemaCompatibilityResult(
                compatible=True,
                status="skipped",
                current_revisions=(),
                expected_heads=expected_heads,
                pending_revisions=(),
                destructive_revisions=(),
                message="alembic_version table absent in non-strict mode.",
            )
        pending = _walk_upgrade_order(sd, "base", "heads") if expected_heads else ()
        destructive = _scan_revisions_for_destructive(sd, pending)
        return SchemaCompatibilityResult(
            compatible=False,
            status="uninitialized",
            current_revisions=(),
            expected_heads=expected_heads,
            pending_revisions=pending,
            destructive_revisions=destructive,
            message=(
                f"Database has no Alembic revision recorded (expected heads: {', '.join(expected_heads) or 'none'})."
            ),
        )

    if set(current_revs) == set(expected_heads):
        return SchemaCompatibilityResult(
            compatible=True,
            status="ok",
            current_revisions=current_revs,
            expected_heads=expected_heads,
            pending_revisions=(),
            destructive_revisions=(),
            message="Database schema matches expected Alembic head(s).",
        )

    # Check whether any current revision is unknown to this image's Alembic tree (e.g., newer migration).
    unknown_revs: List[str] = []
    for rev in current_revs:
        try:
            script = sd.get_revision(rev)
            if script is None:
                unknown_revs.append(rev)
        except Exception:
            unknown_revs.append(rev)

    if unknown_revs:
        return SchemaCompatibilityResult(
            compatible=False,
            status="ahead",
            current_revisions=current_revs,
            expected_heads=expected_heads,
            pending_revisions=(),
            destructive_revisions=(),
            message=(
                f"Database revision(s) {', '.join(current_revs)} are unknown/ahead of "
                f"application head(s) {', '.join(expected_heads)}."
            ),
        )

    # All current revisions exist in ScriptDirectory; determine if every current revision is an ancestor of heads.
    try:
        all_ancestors = {script.revision for script in sd.walk_revisions("base", "heads")}
    except Exception:
        all_ancestors = set()

    if set(current_revs).issubset(all_ancestors):
        ancestors_of_current: set[str] = set()
        for cur in current_revs:
            for anc in sd.walk_revisions("base", cur):
                ancestors_of_current.add(anc.revision)

        pending_list: List[str] = []
        seen_pending: set[str] = set()
        for head in expected_heads:
            for script in reversed(list(sd.walk_revisions("base", head))):
                if script.revision not in ancestors_of_current and script.revision not in seen_pending:
                    seen_pending.add(script.revision)
                    pending_list.append(script.revision)

        pending = tuple(pending_list)
        destructive = _scan_revisions_for_destructive(sd, pending)
        return SchemaCompatibilityResult(
            compatible=False,
            status="behind",
            current_revisions=current_revs,
            expected_heads=expected_heads,
            pending_revisions=pending,
            destructive_revisions=destructive,
            message=(
                f"Database revision(s) {', '.join(current_revs)} are behind "
                f"application head(s) {', '.join(expected_heads)} ({len(pending)} pending)."
            ),
        )

    return SchemaCompatibilityResult(
        compatible=False,
        status="diverged",
        current_revisions=current_revs,
        expected_heads=expected_heads,
        pending_revisions=(),
        destructive_revisions=(),
        message=(
            f"Database revision(s) {', '.join(current_revs)} diverged from "
            f"application head(s) {', '.join(expected_heads)}."
        ),
    )
