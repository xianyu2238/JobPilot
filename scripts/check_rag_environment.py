"""Read-only preflight for the exact database used by JobPilot; never print keys."""

import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from app.core.config import Settings
from app.core.database import Database
from app.core.errors import AppError
from app.core.embeddings import EmbeddingClient


def main():
    db = None
    report = {}
    try:
        settings = Settings()
        db = Database(settings)
        with db.transaction() as session:
            report["database"] = session.scalar(text("SELECT current_database()"))
            available = session.execute(text("SELECT default_version,installed_version FROM pg_available_extensions WHERE name='vector'")).first()
            report["vector_files_available"] = available is not None
            version = session.scalar(text("SELECT extversion FROM pg_extension WHERE extname='vector'"))
            report["vector_version_in_project_database"] = version
            if version:
                rows = session.execute(text("WITH samples(id,embedding) AS (VALUES ('first','[1,0,0]'::public.vector),('second','[0,1,0]'::public.vector)) SELECT id FROM samples ORDER BY embedding OPERATOR(public.<=>) '[0.9,0.1,0]'::public.vector")).scalars().all()
                report["vector_search_passed"] = rows == ["first", "second"]
            else:
                report["vector_search_passed"] = False
                report["next_action"] = "Enable vector in the project database using a PostgreSQL administrator. Enabling it in postgres does not enable it in jobpilot."
        embedding = EmbeddingClient(settings)
        report["embedding_configuration_present"] = {
            "EMBEDDING_BASE_URL": bool(settings.embedding_base_url),
            "EMBEDDING_API_KEY": embedding.key_source() != "missing",
            "EMBEDDING_MODEL": bool(settings.embedding_model),
            "EMBEDDING_DIMENSIONS": settings.embedding_dimensions is not None,
        }
        report["embedding_key_source"] = embedding.key_source()
        print(json.dumps(report, ensure_ascii=True, indent=2))
        return 0 if report["vector_search_passed"] and all(report["embedding_configuration_present"].values()) else 2
    except AppError as exc:
        print(exc.code + ": " + exc.message)
        return 1
    except SQLAlchemyError:
        print("RAG_DATABASE_CHECK_FAILED: Check the configured database, extension permissions and public.vector availability.")
        return 1
    finally:
        if db:
            db.dispose()


if __name__ == "__main__":
    sys.exit(main())
