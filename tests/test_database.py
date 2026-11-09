"""Real migrations and relational invariants, isolated from personal databases."""

from io import StringIO

from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.config import Config
from alembic.migration import MigrationContext
import pytest
from sqlalchemy import func, inspect, select
from sqlalchemy.exc import IntegrityError

from app.core.config import Settings
from app.core.database import Database, build_engine, database_url
from app.core.errors import AppError
from app.models.base import Base
from app.models.persistence import Analysis, ChatMessage, ChatSession, Job, Resume, User


@pytest.fixture
def database(tmp_path):
    settings = Settings(_env_file=None, environment="test", database_url=f"sqlite:///{tmp_path / 'schema.db'}")
    db = Database(settings)
    with db.engine.begin() as connection:
        config = Config("alembic.ini")
        config.attributes["connection"] = connection
        command.upgrade(config, "head")
    yield db
    db.dispose()


def user(session, number):
    value = User(id=f"user_{number}", email=f"person{number}@example.com", display_name=f"Person {number}", password_hash="synthetic-hash-only")
    session.add(value)
    session.flush()
    return value


def test_migration_matches_models_and_can_downgrade_and_reapply(database):
    with database.engine.begin() as connection:
        assert set(inspect(connection).get_table_names()) == set(Base.metadata.tables) | {"alembic_version"}
        assert compare_metadata(MigrationContext.configure(connection), Base.metadata) == []
        config = Config("alembic.ini")
        config.attributes["connection"] = connection
        command.downgrade(config, "base")
        assert set(inspect(connection).get_table_names()) == {"alembic_version"}
        command.upgrade(config, "head")
        assert compare_metadata(MigrationContext.configure(connection), Base.metadata) == []


def test_postgresql_offline_migration_uses_jsonb_and_owner_constraints():
    output = StringIO()
    config = Config("alembic.ini", output_buffer=output)
    config.attributes["offline_url"] = "postgresql+psycopg://offline@localhost/jobpilot"
    command.upgrade(config, "head", sql=True)
    sql = output.getvalue()
    assert "JSONB" in sql
    assert "UNIQUE (user_id)" in sql
    assert "FOREIGN KEY(resume_id, user_id) REFERENCES resumes (id, user_id)" in sql
    assert "FOREIGN KEY(job_id, user_id) REFERENCES jobs (id, user_id)" in sql
    assert "FOREIGN KEY(session_id, user_id) REFERENCES chat_sessions (id, user_id)" in sql


def test_one_current_resume_per_user_and_update_survives_new_engine(database):
    with database.transaction() as session:
        user(session, 1)
        resume = Resume(user_id="user_1", parsed_data={"skills": ["Python"]})
        session.add(resume)
        session.flush()
        resume_id = resume.id
    with pytest.raises(IntegrityError), database.transaction() as session:
        session.add(Resume(user_id="user_1"))
    with database.transaction() as session:
        resume = session.get(Resume, resume_id)
        resume.parsed_data = {"skills": ["Python", "FastAPI"]}
        resume.revision += 1
    settings = Settings(_env_file=None, environment="test", database_url=str(database.engine.url))
    database.dispose()
    restarted = Database(settings)
    try:
        with restarted.transaction() as session:
            assert session.scalar(select(func.count()).select_from(Resume)) == 1
            resume = session.get(Resume, resume_id)
            assert resume.parsed_data["skills"] == ["Python", "FastAPI"]
            assert resume.revision == 2
            assert "resume_versions" not in inspect(restarted.engine).get_table_names()
    finally:
        restarted.dispose()


@pytest.mark.parametrize("foreign_reference", ["resume", "job", "session"])
def test_cross_user_associations_are_rejected_by_database(database, foreign_reference):
    with database.transaction() as session:
        for number in (1, 2):
            user(session, number)
            session.add(Resume(id=f"resume_{number}", user_id=f"user_{number}"))
            session.add(Job(id=f"job_{number}", user_id=f"user_{number}", basis="jd", title="Python", description="Python"))
            session.add(ChatSession(id=f"chat_{number}", user_id=f"user_{number}"))
    with pytest.raises(IntegrityError), database.transaction() as session:
        if foreign_reference == "session":
            session.add(ChatMessage(user_id="user_1", session_id="chat_2", sequence=1, role="user", content="test"))
        else:
            session.add(Analysis(user_id="user_1", resume_id="resume_2" if foreign_reference == "resume" else "resume_1",
                                 job_id="job_2" if foreign_reference == "job" else "job_1",
                                 resume_revision=1, model_name="synthetic", result={"overview": "test"}))


def test_transaction_failure_rolls_back_all_changes(database):
    with pytest.raises(IntegrityError), database.transaction() as session:
        user(session, 1)
        session.add(User(email="person1@example.com", display_name="Duplicate", password_hash="synthetic"))
    with database.transaction() as session:
        assert session.scalar(select(func.count()).select_from(User)) == 0


def test_duplicate_message_sequence_is_rejected(database):
    with database.transaction() as session:
        user(session, 1)
        session.add(ChatSession(id="chat_1", user_id="user_1"))
    with database.transaction() as session:
        session.add(ChatMessage(user_id="user_1", session_id="chat_1", sequence=1, role="user", content="First"))
    with pytest.raises(IntegrityError), database.transaction() as session:
        session.add(ChatMessage(user_id="user_1", session_id="chat_1", sequence=1, role="assistant", content="Duplicate"))


@pytest.mark.parametrize("value", ["", "not-a-url", "mysql://user:secret@localhost/db", "postgresql+psycopg://localhost", "sqlite:///not-production.db"])
def test_invalid_or_missing_configuration_does_not_expose_credentials(value):
    settings = Settings(_env_file=None, database_url=value)
    assert "secret" not in repr(settings)
    with pytest.raises(AppError) as error:
        database_url(settings)
    assert error.value.code in {"DATABASE_NOT_CONFIGURED", "DATABASE_CONFIG_INVALID"}
    assert "secret" not in error.value.message


def test_engine_construction_does_not_connect_or_create_tables():
    settings = Settings(_env_file=None, database_url="postgresql+psycopg://user:secret@127.0.0.1:1/jobpilot")
    engine = build_engine(settings)
    assert engine.dialect.name == "postgresql"
    engine.dispose()
