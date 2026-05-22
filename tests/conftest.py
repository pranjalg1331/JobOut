"""pytest setup.

Force mock-LLM mode for the whole test suite so tests are deterministic
and never hit Gemini. Real LLM calls are exercised manually during dev.

Also redirect the SQLite DB to a temporary file so tests don't pollute
the dev jfc.db, and so each test session starts with empty quota state.
"""

import os
import tempfile

os.environ.setdefault("JFC_MOCK_LLM", "1")
_tmp = tempfile.mkdtemp(prefix="jfc-tests-")
os.environ.setdefault("JFC_DB_PATH", os.path.join(_tmp, "test.db"))

# Ensure schema exists before any test runs (FastAPI lifespan only runs
# inside TestClient context, not for direct function-level tests).
from job_filter_check.db import init_db  # noqa: E402

init_db()
