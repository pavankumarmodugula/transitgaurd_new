from sqlalchemy import create_engine
from sqlalchemy.orm import DeclarativeBase, sessionmaker

from .config import get_settings

settings = get_settings()

_connect_args = {"check_same_thread": False} if settings.database_url.startswith("sqlite") else {}
engine = create_engine(settings.database_url, pool_pre_ping=True, connect_args=_connect_args)
SessionLocal = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)


class Base(DeclarativeBase):
    pass


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def sqlite_sync_schema() -> list[str]:
    """Quick-start (SQLite) mode has no migrations: create missing tables and add any missing columns so a
    database made by an older version keeps working after an update. PostgreSQL uses Alembic instead."""
    if not settings.database_url.startswith("sqlite"):
        return []
    from sqlalchemy import inspect, text
    from . import models  # noqa: F401  (register all tables)
    Base.metadata.create_all(engine)
    added = []
    insp = inspect(engine)
    with engine.begin() as conn:
        for table in Base.metadata.sorted_tables:
            existing = {c["name"] for c in insp.get_columns(table.name)}
            for col in table.columns:
                if col.name in existing:
                    continue
                coltype = col.type.compile(dialect=engine.dialect)
                default = ""
                if not col.nullable:
                    default = " DEFAULT '[]'" if coltype.upper() == "JSON" else (" DEFAULT 0" if coltype.upper() in ("INTEGER", "BOOLEAN", "FLOAT") else " DEFAULT ''")
                conn.execute(text(f'ALTER TABLE "{table.name}" ADD COLUMN "{col.name}" {coltype}{default}'))
                added.append(f"{table.name}.{col.name}")
    return added
