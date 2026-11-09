"""Run synthetic integration checks in disposable schemas of configured PostgreSQL."""

import os
from pathlib import Path
import subprocess
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.core.config import Settings
from app.core.database import database_url
from app.core.errors import AppError


def main():
    try:
        settings = Settings()
        url = database_url(settings)
        if url.get_backend_name() != "postgresql":
            raise AppError(503, "DATABASE_CONFIG_INVALID", "本检查需要 PostgreSQL。")
    except AppError as exc:
        print(exc.code + ": " + exc.message)
        return 1
    # The URL stays in the child environment, never in command-line args or output.
    environment = dict(os.environ)
    environment["JOBPILOT_TEST_DATABASE_URL"] = url.render_as_string(hide_password=False)
    return subprocess.run([sys.executable, "-m", "pytest", "-q", "tests/test_persistence.py"],
        cwd=Path(__file__).resolve().parents[1], env=environment).returncode


if __name__ == "__main__":
    sys.exit(main())
