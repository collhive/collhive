from pathlib import Path

from dotenv import load_dotenv

# The dev env file, read by the backend process when run from source
# (make dev/make dev-backend, a bare uvicorn, the CLI; never pytest, see
# backend/tests/conftest.py). Named ".env.dev" so it is not confused with the
# repo-root ".env" that docker-compose reads for the container flow.
_DEV_ENV_FILENAME = ".env.dev"

_ENV_FILE = Path(__file__).parent / _DEV_ENV_FILENAME


def load_backend_env() -> None:
    """Load backend/.env.dev into os.environ. Idempotent. Existing env vars win.

    No file: no-op. `override=False` — an existing shell-exported env var
    always wins over whatever the file sets.
    """
    if _ENV_FILE.exists():
        load_dotenv(_ENV_FILE, override=False)
