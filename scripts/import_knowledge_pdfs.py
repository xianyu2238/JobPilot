"""Import local interview-prep PDFs into one JobPilot account's knowledge base."""

import argparse
from pathlib import Path
import sys

from sqlalchemy import select

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.core.config import Settings
from app.core.database import Database
from app.core.embeddings import EmbeddingClient
from app.core.errors import AppError
from app.models.persistence import User
from app.services.knowledge_pdf import fragment, parse_knowledge_pdf
from app.services.knowledge_import import import_pdf, prepare_chunks

def process_folder(paths, client, database=None, owner_id=None):
    failures = 0
    for path in paths:
        try:
            payload = path.read_bytes()
            if database is None:
                pages, sections = parse_knowledge_pdf(payload)
                records, inputs = prepare_chunks(sections, client.settings.embedding_max_text_chars)
                print(f"{path.name}: preview; pages={len(pages)}, sections={len(sections)}, "
                      f"chunks={len(records)}, vectors={len(inputs)}")
                for section in sections:
                    lines = [section.heading, *section.lines] if section.heading else section.lines
                    source = fragment(lines)
                    print(f"  {source.page_start}-{source.page_end}  {section.path[-1]}")
            else:
                result = import_pdf(database, client, owner_id, path.name, payload)
                state = "already indexed" if result["status"] == "duplicate" else "indexed"
                print(f"{path.name}: {state}; pages={result['page_count']}, "
                      f"chunks={result['chunk_count']}, vectors={result['vector_count']}", flush=True)
        except (ValueError, OSError) as exc:
            failures += 1
            print(f"{path.name}: {exc}", file=sys.stderr, flush=True)
    return int(failures > 0)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    parser.add_argument("--owner-email", help="Exact JobPilot login email")
    parser.add_argument("--dry-run", action="store_true", help="Preview section and page ranges locally")
    args = parser.parse_args()
    if not args.directory.is_dir():
        parser.error("PDF directory does not exist")
    paths = sorted(path for path in args.directory.iterdir() if path.is_file() and path.suffix.lower() == ".pdf")
    if not paths:
        parser.error("No PDFs found")
    settings = Settings()
    client = EmbeddingClient(settings)
    if args.dry_run:
        return process_folder(paths, client)
    if not args.owner_email:
        parser.error("--owner-email is required for import")
    if settings.embedding_dimensions != 1024 or not client.configured():
        parser.error("Import requires a configured 1024-dimensional embedding model")
    database = Database(settings)
    try:
        with database.transaction() as session:
            owner_id = session.scalar(select(User.id).where(User.email == args.owner_email.strip().lower()))
        if owner_id is None:
            parser.error("No JobPilot account matches --owner-email")
        return process_folder(paths, client, database, owner_id)
    except AppError as exc:
        print(f"{exc.code}: {exc.message}", file=sys.stderr)
        return 1
    finally:
        database.dispose()


if __name__ == "__main__":
    raise SystemExit(main())
