"""
Test-database name guard (L-00b, ADR-0007 D9).

Kept free of ``app`` imports so ``tests/conftest.py`` can call it before the first ``import app``,
when ``DATABASE_URL`` is pinned to ``TEST_DATABASE_URL``.
"""

from sqlalchemy.engine import make_url

TEST_DATABASE_SUFFIX = "_test"


def assert_test_database_url(url: str) -> None:
    """Refuse any database whose name does not end in ``_test``, including a URL with no name."""
    database = make_url(url).database or ""
    if not database.endswith(TEST_DATABASE_SUFFIX):
        raise RuntimeError(
            f"TEST_DATABASE_URL must point at a database ending in '{TEST_DATABASE_SUFFIX}', "
            f"got '{database}'. Refusing to run migrations or tests against it."
        )
