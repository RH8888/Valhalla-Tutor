import threading
from typing import Generator, Optional, Tuple
from sqlalchemy import create_engine, text
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker

from app.core.config import settings
from app.core.db_runtime import get_effective_database_url, get_runtime_generation
from app.models.base import Base


def _build_engine_kwargs(db_url: str) -> dict:
    kwargs: dict = {
        "pool_pre_ping": True,
        "echo": settings.DEBUG,
    }
    if not db_url.startswith("sqlite"):
        kwargs.update(
            {
                "pool_size": settings.DB_POOL_SIZE,
                "max_overflow": settings.DB_MAX_OVERFLOW,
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


def check_db_connectivity(session: Optional[Session] = None) -> Tuple[bool, Optional[str]]:
    """
    Verify database connectivity (SELECT 1 with short timeout on PostgreSQL)
    and schema readiness (core `users` table queryable).
    Returns (True, None) on success or (False, error_message) on failure.
    """
    try:
        if session is not None:
            session.execute(text("SELECT 1"))
            session.execute(text("SELECT 1 FROM users LIMIT 1"))
            return True, None

        ensure_current_engine()
        with engine.connect() as connection:
            dialect_name = getattr(getattr(engine, "dialect", None), "name", "")
            if dialect_name == "postgresql":
                with connection.begin():
                    connection.execute(text("SET LOCAL statement_timeout = 2000"))
                    connection.execute(text("SELECT 1"))
                    connection.execute(text("SELECT 1 FROM users LIMIT 1"))
            else:
                connection.execute(text("SELECT 1"))
                connection.execute(text("SELECT 1 FROM users LIMIT 1"))
        return True, None
    except Exception as exc:
        return False, str(exc)
