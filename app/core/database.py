from contextlib import contextmanager
import threading
from typing import Any, Generator, Optional, Tuple
from sqlalchemy import create_engine, text
from sqlalchemy.engine import Connection, Engine
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import NullPool, StaticPool

from app.core.config import settings
from app.core.db_runtime import get_effective_database_url, get_runtime_generation
from app.models.base import Base


def _build_engine_kwargs(db_url: str) -> dict:
    kwargs: dict = {
        "pool_pre_ping": True,
        "echo": settings.DEBUG,
    }
    if db_url.startswith("sqlite"):
        kwargs["connect_args"] = {"check_same_thread": False}
        if db_url in {"sqlite://", "sqlite:///:memory:"} or ":memory:" in db_url:
            kwargs["poolclass"] = StaticPool
        else:
            kwargs["poolclass"] = NullPool
    else:
        kwargs.update(
            {
                "pool_size": max(1, min(int(settings.DB_POOL_SIZE), 3)),
                "max_overflow": max(0, min(int(settings.DB_MAX_OVERFLOW), 2)),
                "pool_timeout": settings.DB_POOL_TIMEOUT,
                "pool_recycle": settings.DB_POOL_RECYCLE,
            }
        )
    return kwargs


def create_engine_for_url(db_url: str) -> Engine:
    """Create a configured SQLAlchemy 2.0 Engine for the given database URL."""
    return create_engine(db_url, **_build_engine_kwargs(db_url))


_engine_lock = threading.RLock()
_loaded_generation: int = get_runtime_generation()
engine: Engine = create_engine_for_url(get_effective_database_url())

SessionLocal = sessionmaker(
    autocommit=False,
    autoflush=False,
    bind=engine,
)


def get_loaded_generation() -> int:
    return _loaded_generation


def ensure_current_engine() -> Engine:
    """
    Detect runtime DB override generation changes across Uvicorn workers and
    hot-swap the SQLAlchemy Engine and SessionLocal bind without split-brain.
    """
    global engine, _loaded_generation
    current_gen = get_runtime_generation()
    if current_gen == _loaded_generation:
        return engine

    with _engine_lock:
        current_gen = get_runtime_generation()
        if current_gen == _loaded_generation:
            return engine
        new_url = get_effective_database_url()
        new_engine = create_engine_for_url(new_url)
        old_engine = engine
        engine = new_engine
        SessionLocal.configure(bind=new_engine)
        _loaded_generation = current_gen
        try:
            old_engine.dispose()
        except Exception:
            pass
    return engine


def reload_database_engine(*, force: bool = False) -> int:
    """Explicitly reload the SQLAlchemy engine from effective runtime/env DB settings."""
    global engine, _loaded_generation
    if not force:
        ensure_current_engine()
        return _loaded_generation

    with _engine_lock:
        current_gen = get_runtime_generation()
        new_url = get_effective_database_url()
        new_engine = create_engine_for_url(new_url)
        old_engine = engine
        engine = new_engine
        SessionLocal.configure(bind=new_engine)
        _loaded_generation = current_gen
        try:
            old_engine.dispose()
        except Exception:
            pass
    return _loaded_generation


def get_db() -> Generator[Session, None, None]:
    """Dependency that provides a database session and guarantees closure."""
    ensure_current_engine()
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


@contextmanager
def session_scope(app: Optional[Any] = None) -> Generator[Session, None, None]:
    """
    Open a short-lived database session and close it immediately on exit.
    Honors FastAPI `app.dependency_overrides[get_db]` when running under tests.
    """
    override = None
    if app is not None:
        overrides = getattr(app, "dependency_overrides", None)
        if overrides:
            override = overrides.get(get_db)

    if override is not None:
        gen = override()
        db = next(gen)
        try:
            yield db
        finally:
            try:
                next(gen)
            except StopIteration:
                pass
            except Exception:
                pass
        return

    ensure_current_engine()
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def release_db_connection(db: Optional[Session]) -> None:
    """
    Return any checked-out DBAPI connection back to the pool before slow external I/O.
    Only closes clean/read-only transactions so uncommitted pending writes are never discarded.
    """
    if db is None:
        return
    if db.new or db.dirty or db.deleted:
        return
    try:
        if db.in_transaction():
            db.rollback()
    except Exception:
        pass


def _check_schema_for_connectivity(conn_or_session: Any, *, strict_schema: bool) -> Optional[str]:
    from app.core.schema_version import check_schema_compatibility

    compat = check_schema_compatibility(conn_or_session, strict=strict_schema)
    if compat.compatible:
        return None
    if compat.status == "uninitialized":
        return f"Schema not ready: {compat.message}"
    return f"Schema incompatible: {compat.message}"


def check_db_connectivity(
    session: Optional[Session] = None,
    *,
    strict_schema: Optional[bool] = None,
) -> Tuple[bool, Optional[str]]:
    """
    Verify database connectivity (SELECT 1 with short timeout on PostgreSQL),
    core `users` table presence, and Alembic schema compatibility.
    Returns (True, None) on success or (False, error_message) on failure.
    """
    try:
        if session is not None:
            bind = session.get_bind()
            dialect_name = getattr(getattr(bind, "dialect", None), "name", "")
            effective_strict = (dialect_name == "postgresql") if strict_schema is None else strict_schema
            session.execute(text("SELECT 1"))
            session.execute(text("SELECT 1 FROM users LIMIT 1"))
            schema_err = _check_schema_for_connectivity(session, strict_schema=effective_strict)
            if schema_err:
                return False, schema_err
            return True, None

        ensure_current_engine()
        with engine.connect() as connection:
            dialect_name = getattr(getattr(engine, "dialect", None), "name", "")
            effective_strict = (dialect_name == "postgresql") if strict_schema is None else strict_schema
            if dialect_name == "postgresql":
                with connection.begin():
                    connection.execute(text("SET LOCAL statement_timeout = 2000"))
                    connection.execute(text("SELECT 1"))
                    connection.execute(text("SELECT 1 FROM users LIMIT 1"))
                    schema_err = (
                        _check_schema_for_connectivity(connection, strict_schema=effective_strict)
                        if isinstance(connection, Connection)
                        else None
                    )
            else:
                connection.execute(text("SELECT 1"))
                connection.execute(text("SELECT 1 FROM users LIMIT 1"))
                schema_err = (
                    _check_schema_for_connectivity(connection, strict_schema=effective_strict)
                    if isinstance(connection, Connection)
                    else None
                )
            if schema_err:
                return False, schema_err
        return True, None
    except Exception as exc:
        return False, str(exc)
