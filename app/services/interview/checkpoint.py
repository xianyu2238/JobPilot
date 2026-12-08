"""Open durable LangGraph checkpoints using the application's database configuration."""

from contextlib import contextmanager
from pathlib import Path
from threading import Lock

from langgraph.checkpoint.postgres import PostgresSaver


class InterviewCheckpoints:
    def __init__(self, database, directory):
        self.database, self.directory = database, Path(directory)
        self.setup_lock = Lock()
        self.initialized = False

    @contextmanager
    def open(self):
        url = self.database.engine.url
        if url.get_backend_name() == "sqlite":
            # SQLite exists in isolated tests. A separate durable file keeps
            # checkpoint writes independent of the business transaction.
            from langgraph.checkpoint.sqlite import SqliteSaver

            self.directory.mkdir(parents=True, exist_ok=True)
            with SqliteSaver.from_conn_string(str(self.directory / "interview-checkpoints.sqlite3")) as saver:
                yield saver
            return

        dsn = url.set(drivername="postgresql").render_as_string(hide_password=False)
        with PostgresSaver.from_conn_string(dsn) as saver:
            with self.setup_lock:
                if not self.initialized:
                    # Serialize the saver migration across workers and app instances.
                    with saver.conn.cursor() as cursor:
                        cursor.execute("SELECT pg_advisory_lock(681459220031)")
                        try:
                            saver.setup()
                        finally:
                            cursor.execute("SELECT pg_advisory_unlock(681459220031)")
                    self.initialized = True
            yield saver
