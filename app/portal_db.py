import os
from pathlib import Path

from sqlalchemy import create_engine, event
from sqlalchemy.engine import URL
from sqlalchemy.orm import sessionmaker

from app.config import PROJECT_ROOT

DATABASE_URL = os.getenv("PORTAL_DATABASE_URL")
if not DATABASE_URL:
    if os.getenv("PORTAL_DB_HOST"):
        DATABASE_URL = URL.create(
            "postgresql+psycopg", username="cloudpilot", password=os.environ["PORTAL_DB_PASSWORD"],
            host=os.environ["PORTAL_DB_HOST"], database="cloudpilot",
        )
    else:
        DATABASE_URL = f"sqlite:///{(PROJECT_ROOT / 'data' / 'enterprise.db').as_posix()}"
engine = create_engine(DATABASE_URL, pool_pre_ping=True, hide_parameters=True)
SessionLocal = sessionmaker(bind=engine, expire_on_commit=False)

if engine.dialect.name == "sqlite":
    @event.listens_for(engine, "connect")
    def enable_foreign_keys(connection, _):
        cursor = connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()


def portal_db():
    with SessionLocal() as db:
        yield db


def validate_database():
    # A wrong target could expose demonstration tables and personnel through pilot tooling.
    if engine.dialect.name == "sqlite":
        path = Path(engine.url.database or "")
        if path.name in {"support_agent.db", "kimi-recording.db", "kimi-fallback-recording.db"}:
            raise RuntimeError("企业门户需要独立数据库")
        path.parent.mkdir(parents=True, exist_ok=True)
    elif engine.dialect.name != "postgresql":
        raise RuntimeError("企业门户支持 PostgreSQL 和本地 SQLite")
