"""Read credentials without putting them in alembic.ini or logging the URL."""

from alembic import context

from app.core.config import Settings
from app.core.database import build_engine, database_url
from app.models.base import Base
import app.models.persistence  # noqa: F401 -- register all model metadata

config = context.config
target_metadata = Base.metadata


def run(connection):
    context.configure(connection=connection, target_metadata=target_metadata, compare_type=True)
    with context.begin_transaction():
        context.run_migrations()


if context.is_offline_mode():
    # Tests may supply a synthetic URL, never copied into production config.
    url = config.attributes.get("offline_url") or database_url(Settings())
    context.configure(url=url, target_metadata=target_metadata, literal_binds=True, compare_type=True)
    with context.begin_transaction():
        context.run_migrations()
elif config.attributes.get("connection") is not None:
    run(config.attributes["connection"])
else:
    engine = build_engine(Settings())
    try:
        with engine.connect() as connection:
            run(connection)
    finally:
        engine.dispose()
