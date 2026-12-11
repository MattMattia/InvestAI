"""
Unit tests for the connection budget and the production fail-closed validator (L-04, D15, R17).
"""

import base64
import importlib.util
from pathlib import Path
from unittest.mock import patch

import pytest
from alembic.config import Config
from app.core.config import Settings, settings
from pydantic import ValidationError
from sqlalchemy.engine import make_url

pytestmark = pytest.mark.unit

DEV_JWT_KEY = "investai-insecure-dev-secret-key-change-in-production-min-32-bytes-length-xyz"
RESERVED_USER = "in@vest"
RESERVED_PASSWORD = "p@ss:w/rd#%?"  # noqa: S105 - test value with URI reserved characters

PRODUCTION_VALUES = {
    "ENVIRONMENT": "production",
    "POSTGRES_PASSWORD": "a-real-production-password",
    "JWT_SECRET_KEY": "a-production-jwt-secret-key-with-more-than-32-bytes",
    "METRICS_SCRAPE_TOKEN": "scrape-token",
    # Built at runtime: no file holds a key-shaped literal (L-02).
    "SECRET_VAULT_KEKS": "k1:" + base64.b64encode(bytes(32)).decode(),
    "SECRET_VAULT_ACTIVE_KEK_ID": "k1",
}


@pytest.fixture(autouse=True)
def isolated_environment(monkeypatch):
    """Settings must see only the arguments of each test, not the developer's environment."""
    for name in Settings.model_fields:
        monkeypatch.delenv(name, raising=False)


def build_settings(**values) -> Settings:
    values.setdefault("DATABASE_URL", None)
    return Settings(_env_file=None, **values)


def test_connection_budget_defaults():
    built = build_settings()

    assert built.REDIS_URL == "redis://localhost:6379/0"
    assert built.DB_POOL_SIZE == 5
    assert built.DB_MAX_OVERFLOW == 10
    assert built.MIGRATION_LOCK_TIMEOUT_SECONDS == 30


def test_production_accepts_complete_configuration():
    assert build_settings(**PRODUCTION_VALUES).ENVIRONMENT == "production"


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("POSTGRES_PASSWORD", "postgres"),
        ("POSTGRES_PASSWORD", ""),
        ("JWT_SECRET_KEY", DEV_JWT_KEY),
        ("JWT_SECRET_KEY", ""),
        ("METRICS_SCRAPE_TOKEN", None),
        ("METRICS_SCRAPE_TOKEN", ""),
        ("SECRET_VAULT_KEKS", None),
        ("SECRET_VAULT_KEKS", ""),
        ("SECRET_VAULT_ACTIVE_KEK_ID", None),
        ("SECRET_VAULT_ACTIVE_KEK_ID", ""),
        ("DATABASE_URL", "sqlite+aiosqlite:///./investai_dev.db"),
    ],
)
def test_production_rejects_insecure_values(field, value):
    with pytest.raises(ValidationError, match=field):
        build_settings(**{**PRODUCTION_VALUES, field: value})


def test_production_error_does_not_echo_secret_values():
    values = {**PRODUCTION_VALUES, "METRICS_SCRAPE_TOKEN": ""}

    with pytest.raises(ValidationError) as excinfo:
        build_settings(**values)

    assert PRODUCTION_VALUES["POSTGRES_PASSWORD"] not in str(excinfo.value)


def test_development_defaults_are_accepted():
    assert build_settings(ENVIRONMENT="development").ENVIRONMENT == "development"


@pytest.mark.parametrize("base", [{"ENVIRONMENT": "development"}, PRODUCTION_VALUES])
def test_pool_up_to_fifteen_connections_is_accepted(base):
    assert build_settings(**base, DB_POOL_SIZE=5, DB_MAX_OVERFLOW=10).DB_POOL_SIZE == 5


@pytest.mark.parametrize("base", [{"ENVIRONMENT": "development"}, PRODUCTION_VALUES])
@pytest.mark.parametrize(("pool_size", "max_overflow"), [(10, 10), (5, 11)])
def test_pool_above_fifteen_connections_is_rejected(base, pool_size, max_overflow):
    with pytest.raises(ValidationError, match="DB_POOL_SIZE"):
        build_settings(**base, DB_POOL_SIZE=pool_size, DB_MAX_OVERFLOW=max_overflow)


@pytest.mark.parametrize(
    "base",
    [PRODUCTION_VALUES, {"ENVIRONMENT": "development", "USE_SQLITE_FALLBACK": False}],
)
@pytest.mark.parametrize("uri_property", ["ASYNC_DATABASE_URI", "SYNC_DATABASE_URI"])
def test_reserved_characters_survive_the_database_uri(base, uri_property):
    built = build_settings(
        **{**base, "POSTGRES_USER": RESERVED_USER, "POSTGRES_PASSWORD": RESERVED_PASSWORD}
    )

    url = make_url(getattr(built, uri_property))

    assert url.username == RESERVED_USER
    assert url.password == RESERVED_PASSWORD
    assert url.host == built.POSTGRES_SERVER


def _load_alembic_env():
    path = Path(__file__).resolve().parents[2] / "alembic" / "env.py"
    spec = importlib.util.spec_from_file_location("investai_alembic_env_under_test", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_reserved_password_survives_alembic_config_parser():
    env = _load_alembic_env()
    cfg = Config()

    with (
        patch.object(settings, "DATABASE_URL", None),
        patch.object(settings, "ENVIRONMENT", "production"),
        patch.object(settings, "POSTGRES_USER", RESERVED_USER),
        patch.object(settings, "POSTGRES_PASSWORD", RESERVED_PASSWORD),
    ):
        env.resolve_alembic_database_url(cfg)

    url = make_url(cfg.get_main_option("sqlalchemy.url"))
    assert url.username == RESERVED_USER
    assert url.password == RESERVED_PASSWORD
