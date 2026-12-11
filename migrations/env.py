"""Read credentials without putting them in alembic.ini or logging the URL."""

from alembic import context

from app.core.config import Settings
from app.core.database import build_engine, database_url
from app.models.base import Base
import app.models.knowledge  # noqa: F401 -- registers knowledge and persistence metadata
import app.models.interview  # noqa: F401 -- registers interview metadata
import app.models.agent_memory  # noqa: F401 -- registers memory metadata
from app.models.vector import Vector

config = context.config
target_metadata = Base.metadata
CHECKPOINT_TABLES = {"checkpoint_migrations", "checkpoints", "checkpoint_blobs", "checkpoint_writes"}


def include_name(name, object_type, _parent_names):
    return object_type != "table" or name not in CHECKPOINT_TABLES


def run(connection):
    dialect = connection.dialect
    reflected_types = getattr(dialect, "ischema_names", None)
    if dialect.name == "postgresql":
        dialect.ischema_names = {**reflected_types, "vector": Vector, "public.vector": Vector}
    try:
        context.configure(connection=connection, target_metadata=target_metadata, compare_type=True, include_name=include_name)
        with context.begin_transaction():
            context.run_migrations()
    finally:
        if dialect.name == "postgresql":
            dialect.ischema_names = reflected_types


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
