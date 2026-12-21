import asyncio
import concurrent.futures
import logging
import socket
from typing import Annotated, Literal
from urllib.parse import quote

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

logger = logging.getLogger("investai.config")

# Development-only placeholders; production rejects them (L-04, D15).
DEV_JWT_SECRET_KEY = "investai-insecure-dev-secret-key-change-in-production-min-32-bytes-length-xyz"  # noqa: S105
DEV_POSTGRES_PASSWORD = "postgres"  # noqa: S105
# Browser origins allowed to open /ws/market in development (L-06, T-1.2.7).
DEFAULT_WS_ALLOWED_ORIGINS = [
    "http://localhost:5173",
    "http://127.0.0.1:5173",
    "http://localhost:3000",
    "http://127.0.0.1:3000",
]
# Per-process ceiling for pool_size + max_overflow (L-04, I5).
MAX_DB_CONNECTIONS_PER_PROCESS = 15


def check_postgres_connection(
    user: str, password: str, server: str, port: int, db_name: str
) -> bool:
    """Probes if the configured PostgreSQL database is live and accessible."""
    try:
        with socket.create_connection((server, port), timeout=0.3):
            pass
    except (TimeoutError, OSError):
        return False

    try:
        import asyncpg

        async def _probe():
            conn = await asyncpg.connect(
                user=user,
                password=password,
                host=server,
                port=port,
                database=db_name,
                timeout=0.6,
            )
            await conn.close()
            return True

        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = None

        if loop and loop.is_running():
            with concurrent.futures.ThreadPoolExecutor(max_workers=1) as executor:
                return executor.submit(lambda: asyncio.run(_probe())).result(timeout=1.0)
        else:
            return asyncio.run(_probe())
    except Exception:
        return False


class Settings(BaseSettings):
    """
    Application Settings loaded from environment variables (.env).
    Strictly validated using Pydantic v2 Settings.
    Features automatic fallback to local SQLite for zero-config local development.
    """

    # Environment & Project Details
    ENVIRONMENT: str = "development"
    PROJECT_NAME: str = "InvestAI Portfolio & Risk Platform"
    API_V1_STR: str = "/api/v1"
    SECRET_KEY: str = "change_this_to_a_secure_random_secret_in_production_32_chars_min"  # noqa: S105  # development-only placeholder default
    JWT_SECRET_KEY: SecretStr = SecretStr(DEV_JWT_SECRET_KEY)
    JWT_ALGORITHM: str = "HS256"
    ACCESS_TOKEN_EXPIRE_MINUTES: int = 30
    REFRESH_TOKEN_EXPIRE_DAYS: int = 7

    # Defensive Rate Limiting for Authentication Endpoints (Módulo 5.4 - Fase 2)
    RATE_LIMITING_ENABLED: bool = True
    AUTH_RATE_LIMIT_LOGIN_ACCOUNT_MAX: int = 5
    AUTH_RATE_LIMIT_LOGIN_IP_MAX: int = 20
    AUTH_RATE_LIMIT_LOGIN_WINDOW_SECONDS: int = 60
    AUTH_RATE_LIMIT_REGISTER_MAX: int = 3
    AUTH_RATE_LIMIT_REGISTER_WINDOW_SECONDS: int = 300

    @field_validator("JWT_SECRET_KEY", mode="after")
    @classmethod
    def validate_jwt_secret_key(cls, v: SecretStr) -> SecretStr:
        raw = v.get_secret_value()
        if len(raw.encode("utf-8")) < 32:
            raise ValueError("JWT_SECRET_KEY must be at least 32 bytes (256 bits)")
        return v

    @field_validator("REFRESH_TOKEN_EXPIRE_DAYS", mode="after")
    @classmethod
    def validate_refresh_token_expire_days(cls, v: int) -> int:
        if not (1 <= v <= 90):
            raise ValueError("REFRESH_TOKEN_EXPIRE_DAYS must be between 1 and 90")
        return v

    # PostgreSQL Database Connection
    POSTGRES_SERVER: str = "localhost"
    POSTGRES_PORT: int = 5432
    POSTGRES_USER: str = "postgres"
    POSTGRES_PASSWORD: str = DEV_POSTGRES_PASSWORD
    POSTGRES_DB: str = "investai_db"

    # Connection pool per process and bounded wait for the migration locks (L-04, I4/I5)
    DB_POOL_SIZE: int = Field(default=5, ge=1)
    DB_MAX_OVERFLOW: int = Field(default=10, ge=0)
    MIGRATION_LOCK_TIMEOUT_SECONDS: int = Field(default=30, ge=1)

    # Taskiq broker (L-04) and shared market state (L-05)
    REDIS_URL: str = "redis://localhost:6379/0"

    # Shared market state (L-05, T-1.2.5, D3). "memory" keeps one process as the only source;
    # "redis" shares one snapshot between uvicorn workers and elects a single leader that
    # calls external providers. No automatic fallback from "redis" to "memory".
    MARKET_STATE_BACKEND: Literal["memory", "redis"] = "memory"
    # Uvicorn workers; Compose passes the same value to --workers.
    WEB_CONCURRENCY: int = Field(default=1, ge=1)

    # Market socket /ws/market (L-06, T-1.2.7). A browser Origin outside this list is rejected
    # in the handshake (CSWSH); "*" fails startup. Comma-separated in the environment.
    WS_ALLOWED_ORIGINS: Annotated[list[str], NoDecode] = Field(
        default_factory=lambda: list(DEFAULT_WS_ALLOWED_ORIGINS)
    )
    WS_AUTH_TIMEOUT_SECONDS: float = Field(default=5.0, gt=0)
    WS_MAX_CONNECTIONS_PER_USER: int = Field(default=5, ge=1)
    WS_MAX_CONNECTIONS_PER_WORKER: int = Field(default=250, ge=1)
    # Must match uvicorn's --ws-max-size in every launch command.
    WS_MAX_MESSAGE_BYTES: int = Field(default=4096, ge=256)

    @field_validator("WS_ALLOWED_ORIGINS", mode="before")
    @classmethod
    def parse_ws_allowed_origins(cls, v: str | list[str]) -> list[str]:
        if isinstance(v, str):
            v = [item.strip() for item in v.split(",")]
        if not isinstance(v, list):
            raise ValueError("WS_ALLOWED_ORIGINS must be a comma-separated list of origins")
        origins = [str(item).strip() for item in v if str(item).strip()]
        if "*" in origins:
            raise ValueError("WS_ALLOWED_ORIGINS must list explicit origins; '*' is not allowed")
        return origins

    # SQLite fallback for local development without Docker
    USE_SQLITE_FALLBACK: bool = True
    SQLITE_DB_PATH: str = "investai_dev.db"

    # Explicit override if desired
    DATABASE_URL: str | None = None

    # CORS Origins
    BACKEND_CORS_ORIGINS: list[str] = [
        "http://localhost:5173",
        "http://127.0.0.1:5173",
        "http://localhost:3000",
        "*",
    ]

    @field_validator("BACKEND_CORS_ORIGINS", mode="before")
    @classmethod
    def assemble_cors_origins(cls, v: str | list[str]) -> list[str]:
        if isinstance(v, str) and not v.startswith("["):
            return [i.strip() for i in v.split(",") if i.strip()]
        elif isinstance(v, list | str):
            return v
        raise ValueError(v)

    # Risk Engine Default Parameters (Deterministic Constraints)
    DEFAULT_MAX_ASSET_CONCENTRATION_PCT: float = 15.0
    DEFAULT_MAX_SECTOR_CONCENTRATION_PCT: float = 30.0
    DEFAULT_MIN_FIXED_INCOME_PCT: float = 20.0
    DEFAULT_REBALANCE_TOLERANCE_BAND_PCT: float = 5.0
    DEFAULT_MAX_ACCEPTABLE_DRAWDOWN_PCT: float = 15.0

    # Market Data Caching TTL in seconds
    MARKET_DATA_CACHE_TTL_SECONDS: int = 60
    MARKET_DATA_BASE_URL: str = "https://api.investai.market"
    # Real-price freshness (L-03): LIVE up to DELAYED_AFTER, DELAYED up to STALE_AFTER (TTL),
    # then STALE. Validated at startup (both > 0, DELAYED_AFTER < STALE_AFTER).
    MARKET_DATA_DELAYED_AFTER_SECONDS: float = 90.0
    MARKET_DATA_STALE_AFTER_SECONDS: float = 600.0

    # Observability & Metrics Scrape Authentication (Módulo 8.3)
    METRICS_SCRAPE_TOKEN: str | None = None
    # OpenTelemetry tracing (L-06, T-1.2.8). "none" keeps trace IDs in logs with zero network I/O.
    OTEL_EXPORTER: Literal["none", "console", "otlp"] = "none"
    OTEL_EXPORTER_OTLP_ENDPOINT: str = "http://otel-collector:4318"
    OTEL_TRACES_SAMPLER_RATIO: float = Field(default=1.0, ge=0.0, le=1.0)

    # SecretVault envelope encryption (L-02). No defaults: the vault fails closed without them.
    # SECRET_VAULT_KEKS: comma-separated "<kek_id>:<base64 32-byte key>" pairs.
    SECRET_VAULT_KEKS: SecretStr | None = None
    SECRET_VAULT_ACTIVE_KEK_ID: str | None = None

    @model_validator(mode="after")
    def validate_connection_budget(self) -> "Settings":
        total = self.DB_POOL_SIZE + self.DB_MAX_OVERFLOW
        if total > MAX_DB_CONNECTIONS_PER_PROCESS:
            raise ValueError(
                f"DB_POOL_SIZE + DB_MAX_OVERFLOW is {total}; "
                f"the per-process maximum is {MAX_DB_CONNECTIONS_PER_PROCESS}"
            )
        return self

    @model_validator(mode="after")
    def validate_market_state_backend(self) -> "Settings":
        """Per-process market state cannot serve several workers, in any environment (D3)."""
        if self.MARKET_STATE_BACKEND == "memory" and self.WEB_CONCURRENCY > 1:
            raise ValueError(
                "MARKET_STATE_BACKEND=memory supports a single worker; "
                "use MARKET_STATE_BACKEND=redis or WEB_CONCURRENCY=1"
            )
        return self

    @model_validator(mode="after")
    def validate_production_secrets(self) -> "Settings":
        """Fail closed in production (L-04, D15). Messages name variables, never values."""
        if self.ENVIRONMENT != "production":
            return self

        keks = self.SECRET_VAULT_KEKS.get_secret_value() if self.SECRET_VAULT_KEKS else ""
        checks = {
            "POSTGRES_PASSWORD": self.POSTGRES_PASSWORD in ("", DEV_POSTGRES_PASSWORD),
            "JWT_SECRET_KEY": self.JWT_SECRET_KEY.get_secret_value() == DEV_JWT_SECRET_KEY,
            "METRICS_SCRAPE_TOKEN": not self.METRICS_SCRAPE_TOKEN,
            "SECRET_VAULT_KEKS": not keks,
            "SECRET_VAULT_ACTIVE_KEK_ID": not self.SECRET_VAULT_ACTIVE_KEK_ID,
            "DATABASE_URL": (self.DATABASE_URL or "").startswith("sqlite"),
        }
        invalid = [name for name, failed in checks.items() if failed]
        if invalid:
            raise ValueError(
                "Missing or development-only values are not allowed in production: "
                + ", ".join(invalid)
            )
        return self

    def _postgres_uri(self, driver: str) -> str:
        """Build a PostgreSQL URI with percent-encoded credentials (L-04, R17)."""
        user = quote(self.POSTGRES_USER, safe="")
        password = quote(self.POSTGRES_PASSWORD, safe="")
        return (
            f"{driver}://{user}:{password}"
            f"@{self.POSTGRES_SERVER}:{self.POSTGRES_PORT}/{self.POSTGRES_DB}"
        )

    @property
    def is_postgres_available(self) -> bool:
        if self.ENVIRONMENT == "production":
            return True
        return check_postgres_connection(
            self.POSTGRES_USER,
            self.POSTGRES_PASSWORD,
            self.POSTGRES_SERVER,
            self.POSTGRES_PORT,
            self.POSTGRES_DB,
        )

    @property
    def ASYNC_DATABASE_URI(self) -> str:
        """
        Asynchronous database connection URI.
        Falls back automatically to local SQLite in development if PostgreSQL is unreachable.
        """
        if self.DATABASE_URL:
            return self.DATABASE_URL
        if (
            self.ENVIRONMENT != "production"
            and self.USE_SQLITE_FALLBACK
            and not self.is_postgres_available
        ):
            return f"sqlite+aiosqlite:///./{self.SQLITE_DB_PATH}"
        return self._postgres_uri("postgresql+asyncpg")

    @property
    def SYNC_DATABASE_URI(self) -> str:
        """
        Synchronous database connection URI for migrations and inspections.
        """
        if self.DATABASE_URL:
            return self.DATABASE_URL.replace("+asyncpg", "").replace("+aiosqlite", "")
        if (
            self.ENVIRONMENT != "production"
            and self.USE_SQLITE_FALLBACK
            and not self.is_postgres_available
        ):
            return f"sqlite:///./{self.SQLITE_DB_PATH}"
        return self._postgres_uri("postgresql")

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=True,
        extra="ignore",
        # Validation errors must never echo secrets into logs.
        hide_input_in_errors=True,
    )


settings = Settings()
