"""Check PostgreSQL connectivity/schema without logging credentials or table data."""

from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from alembic.config import Config
from alembic.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy import inspect, text
from sqlalchemy.exc import SQLAlchemyError

from app.core.config import Settings
from app.core.database import build_engine
from app.core.errors import AppError
from app.models.base import Base
import app.models.persistence  # noqa: F401


def main() -> int:
    engine = None
    try:
        settings = Settings()
        engine = build_engine(settings)
        with engine.connect() as connection:
            connection.execute(text("SELECT 1"))
            config = Config(str(Path(__file__).resolve().parents[1] / "alembic.ini"))
            expected = set(ScriptDirectory.from_config(config).get_heads())
            actual = set(MigrationContext.configure(connection).get_current_heads())
            missing = sorted(set(Base.metadata.tables) - set(inspect(connection).get_table_names()))
        if actual != expected or missing:
            print("DATABASE_MIGRATION_REQUIRED: 连接成功，但迁移未完成；请运行 python -m alembic upgrade head。")
            return 2
        print("DATABASE_OK: 连接成功，8 张业务表及当前迁移已就绪。")
        return 0
    except AppError as exc:
        print(f"{exc.code}: {exc.message}")
        return 1
    except SQLAlchemyError:
        print("DATABASE_UNAVAILABLE: 无法连接数据库，请检查服务、地址、账号、密码及数据库是否存在。")
        return 1
    finally:
        if engine is not None:
            engine.dispose()


if __name__ == "__main__":
    sys.exit(main())
