from sqlalchemy import create_engine, inspect
from sqlalchemy.orm import DeclarativeBase, sessionmaker

from .config import settings

database_url = settings.database_url
if database_url.startswith("postgres://"):
    database_url = database_url.replace("postgres://", "postgresql+psycopg://", 1)
elif database_url.startswith("postgresql://"):
    database_url = database_url.replace("postgresql://", "postgresql+psycopg://", 1)

connect_args = {"check_same_thread": False} if database_url.startswith("sqlite") else {}
engine = create_engine(database_url, connect_args=connect_args, pool_pre_ping=True)
SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False)


class Base(DeclarativeBase):
    pass


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def upgrade_catalog_deezer_id() -> bool:
    """Widen legacy PostgreSQL Deezer IDs from INTEGER to BIGINT.

    create_all() creates missing tables but never changes existing columns.
    This idempotent migration preserves existing rows and indexes.
    """
    if engine.dialect.name != "postgresql":
        return False

    inspector = inspect(engine)
    if not inspector.has_table("catalog_tracks"):
        return False

    columns = {column["name"]: column["type"] for column in inspector.get_columns("catalog_tracks")}
    deezer_type = columns.get("deezer_id")
    if deezer_type is None:
        raise RuntimeError("catalog_tracks.deezer_id column is missing")

    if deezer_type.__class__.__name__.lower() == "bigint":
        return False

    with engine.begin() as connection:
        connection.exec_driver_sql(
            "ALTER TABLE catalog_tracks "
            "ALTER COLUMN deezer_id TYPE BIGINT "
            "USING deezer_id::BIGINT"
        )
    return True
