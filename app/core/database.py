"""Explicit database lifecycle. Importing the app never creates or migrates tables."""

from contextlib import contextmanager

from sqlalchemy import Engine, create_engine, event
from sqlalchemy.engine import make_url
from sqlalchemy.orm import sessionmaker

from app.core.config import Settings
from app.core.errors import AppError


def database_url(settings: Settings):
    raw = settings.database_url.get_secret_value().strip()
    if not raw:
        raise AppError(503, "DATABASE_NOT_CONFIGURED", "请先在本地 .env 配置 JOBPILOT_DATABASE_URL。")
    try:
        url = make_url(raw)
    except Exception:
        raise AppError(503, "DATABASE_CONFIG_INVALID", "数据库连接配置格式无效，请检查本地配置。") from None
    if url.drivername == "sqlite" and settings.environment == "test":
        return url
    if url.drivername != "postgresql+psycopg" or not url.database:
        raise AppError(503, "DATABASE_CONFIG_INVALID", "请使用 postgresql+psycopg 连接，并指定数据库名。")
    return url


def build_engine(settings: Settings) -> Engine:
    url = database_url(settings)
    arguments = {"check_same_thread": False} if url.get_backend_name() == "sqlite" else {
        "connect_timeout": settings.database_connect_timeout_seconds,
    }
    engine = create_engine(url, pool_pre_ping=True, echo=False, hide_parameters=True, connect_args=arguments)
    if url.get_backend_name() == "sqlite":
        @event.listens_for(engine, "connect")
        def enable_foreign_keys(connection, _):
            connection.execute("PRAGMA foreign_keys=ON")
    return engine


class Database:
    def __init__(self, settings: Settings):
        self.engine = build_engine(settings)
        self.sessions = sessionmaker(self.engine, expire_on_commit=False)

    @contextmanager
    def transaction(self):
        with self.sessions.begin() as session:
            yield session

    def dispose(self):
        self.engine.dispose()
