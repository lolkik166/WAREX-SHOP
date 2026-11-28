from pathlib import Path

from sqlalchemy import create_engine, event
from sqlalchemy.engine import make_url
from sqlalchemy.orm import DeclarativeBase, sessionmaker

from app.config import get_settings


class Base(DeclarativeBase):
    pass


def _engine_for_url(url: str):
    if url.startswith("postgres://"):
        url = "postgresql+psycopg://" + url.removeprefix("postgres://")
    elif url.startswith("postgresql://"):
        url = "postgresql+psycopg://" + url.removeprefix("postgresql://")
    if url.startswith("sqlite:") and url != "sqlite:///:memory:":
        db_part = make_url(url).database
        if db_part and db_part != ":memory:":
            Path(db_part).parent.mkdir(parents=True, exist_ok=True)
    kwargs = {"check_same_thread": False} if url.startswith("sqlite:") else {}
    db_engine = create_engine(url, pool_pre_ping=True, connect_args=kwargs)
    if url.startswith("sqlite:"):
        @event.listens_for(db_engine, "connect")
        def _sqlite_pragmas(dbapi_connection, _record):
            cursor = dbapi_connection.cursor()
            cursor.execute("PRAGMA foreign_keys=ON")
            cursor.execute("PRAGMA busy_timeout=5000")
            cursor.close()
    return db_engine


engine = _engine_for_url(get_settings().database_url)
SessionLocal = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)


def ensure_telegram_product_photo_column() -> None:
    """Add the bot photo reference to existing databases without losing products."""
    if engine.dialect.name == "sqlite":
        with engine.begin() as connection:
            columns = {row[1] for row in connection.exec_driver_sql("PRAGMA table_info(products)")}
            if "telegram_file_id" not in columns:
                connection.exec_driver_sql("ALTER TABLE products ADD COLUMN telegram_file_id VARCHAR(255)")
    elif engine.dialect.name == "postgresql":
        with engine.begin() as connection:
            connection.exec_driver_sql(
                "ALTER TABLE products ADD COLUMN IF NOT EXISTS telegram_file_id VARCHAR(255)"
            )


def get_db():
    session = SessionLocal()
    try:
        yield session
    finally:
        session.close()
