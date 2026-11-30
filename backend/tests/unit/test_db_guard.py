"""
The test-database name guard (L-00b, ADR-0007 D9): the harness must refuse any database whose
name does not end in ``_test`` before it migrates, writes or even imports the app.
"""

import os
import subprocess
import sys
from pathlib import Path

import pytest

from tests.db_guard import assert_test_database_url

pytestmark = pytest.mark.unit

BACKEND_DIR = Path(__file__).resolve().parents[2]


@pytest.mark.parametrize(
    "url",
    [
        "postgresql+asyncpg://postgres:postgres@localhost:5432/investai_db",
        "postgresql+asyncpg://postgres:postgres@localhost:5432/investai_test_backup",
        "postgresql+asyncpg://postgres:postgres@localhost:5432",
    ],
)
def test_guard_rejects_databases_not_ending_in_test(url: str) -> None:
    with pytest.raises(RuntimeError, match="must point at a database ending in '_test'"):
        assert_test_database_url(url)


def test_guard_accepts_a_test_database() -> None:
    assert_test_database_url("postgresql+asyncpg://postgres:postgres@localhost:5432/investai_test")


def test_conftest_refuses_a_non_test_url_before_importing_the_app() -> None:
    env = {
        **os.environ,
        "PYTHONPATH": str(BACKEND_DIR),
        "TEST_DATABASE_URL": "postgresql+asyncpg://postgres:postgres@localhost:5432/investai_db",
    }
    probe = "import sys, tests.conftest; print('app' in sys.modules)"

    result = subprocess.run(  # noqa: S603  # fixed interpreter and arguments
        [sys.executable, "-c", probe],
        cwd=BACKEND_DIR,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )

    assert result.returncode != 0
    assert "must point at a database ending in '_test'" in result.stderr
    assert "investai_db" in result.stderr
