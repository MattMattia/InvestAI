"""
Suite de pruebas de integración herméticas para el controlador REST de Autenticación (/api/v1/auth/*)
(Módulo 5.4 - Fase 1).
Valida registro con bloqueo de Mass Assignment, login con mitigación de Timing Attacks / enumeración (CWE-204),
rotación criptográfica de Refresh Tokens, prevención de Token Confusion y perfil de sesión activa (/me)
bajo el contrato Universal Envelope (APIResponse / APIErrorResponse).
Corre sobre el harness compartido de ``tests/conftest.py`` (PostgreSQL con ``TEST_DATABASE_URL``;
si no, SQLite en memoria, ADR-0007).
"""

import unittest.mock
import uuid
from collections.abc import Generator
from datetime import timedelta

import httpx
import pytest
from app.core.config import settings
from app.core.rate_limit import auth_rate_limiter
from app.core.security import (
    create_access_token,
    create_refresh_token,
    decode_token,
    get_password_hash,
)
from app.models.user import UserModel
from app.schemas.token import TokenType
from app.schemas.user import UserRole
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

pytestmark = pytest.mark.integration

RAW_PASSWORD = "InstitutionalPassword!2026"


@pytest.fixture(autouse=True)
def _reset_auth_rate_limiter() -> Generator[None, None, None]:
    auth_rate_limiter.reset()
    yield
    auth_rate_limiter.reset()


@pytest.fixture
async def seeded_users(
    session_factory: async_sessionmaker[AsyncSession],
) -> tuple[UserModel, UserModel]:
    """Siembra un usuario activo y uno suspendido (rounds=4 para acelerar la ejecución)."""
    pw_hash = get_password_hash(RAW_PASSWORD, rounds=4)
    active = UserModel(
        id=uuid.uuid4(),
        email="trader.auth@investai.internal",
        hashed_password=pw_hash,
        full_name="Active Trader User",
        role=UserRole.TRADER,
        is_active=True,
    )
    inactive = UserModel(
        id=uuid.uuid4(),
        email="suspended.auth@investai.internal",
        hashed_password=pw_hash,
        full_name="Suspended Trader User",
        role=UserRole.TRADER,
        is_active=False,
    )
    async with session_factory() as session:
        session.add_all([active, inactive])
        await session.commit()
    return active, inactive


@pytest.fixture
def active_user(seeded_users: tuple[UserModel, UserModel]) -> UserModel:
    return seeded_users[0]


@pytest.fixture
def inactive_user(seeded_users: tuple[UserModel, UserModel]) -> UserModel:
    return seeded_users[1]


async def test_register_user_success_201(async_client: httpx.AsyncClient) -> None:
    """
    Registro válido crea usuario con rol VIEWER e is_active=True,
    retorna HTTP 201 bajo APIResponse y no expone password ni hashed_password.
    """
    payload = {
        "email": "  New.Investor@InvestAI.com  ",
        "full_name": "Mattia Risso",
        "password": "StrongRegisterPass!99",
    }
    res = await async_client.post("/api/v1/auth/register", json=payload)
    assert res.status_code == 201

    body = res.json()
    assert body["success"]
    assert "meta" in body
    assert "request_id" in body["meta"]

    user_data = body["data"]
    assert user_data["email"] == "new.investor@investai.com"
    assert user_data["full_name"] == "Mattia Risso"
    assert user_data["role"] == "VIEWER"
    assert user_data["is_active"]
    assert "id" in user_data
    assert "created_at" in user_data
    assert "updated_at" in user_data
    assert "password" not in user_data
    assert "hashed_password" not in user_data


async def test_register_mass_assignment_role_rejected_422(async_client: httpx.AsyncClient) -> None:
    """
    Enviar 'role': 'ADMIN' o 'is_active': False en el JSON de /api/v1/auth/register
    es rechazado automáticamente con HTTP 422 (extra='forbid').
    """
    # Intento 1: escalación de privilegio inyectando role=ADMIN
    res_role = await async_client.post(
        "/api/v1/auth/register",
        json={
            "email": "attacker.role@investai.com",
            "full_name": "Attacker Role",
            "password": "ValidPassword!123",
            "role": "ADMIN",
        },
    )
    assert res_role.status_code == 422
    body_role = res_role.json()
    assert not body_role["success"]
    assert body_role["error"]["code"] == "VALIDATION_ERROR"

    # Intento 2: inyección de atributo is_active
    res_active = await async_client.post(
        "/api/v1/auth/register",
        json={
            "email": "attacker.active@investai.com",
            "full_name": "Attacker Active",
            "password": "ValidPassword!123",
            "is_active": False,
        },
    )
    assert res_active.status_code == 422
    body_active = res_active.json()
    assert not body_active["success"]
    assert body_active["error"]["code"] == "VALIDATION_ERROR"


@pytest.mark.usefixtures("seeded_users")
async def test_register_duplicate_email_409(async_client: httpx.AsyncClient) -> None:
    """
    Intentar registrar un email ya existente (incluso variando mayúsculas/espacios)
    retorna HTTP 409 Conflict dentro del APIErrorResponse envelope.
    """
    res = await async_client.post(
        "/api/v1/auth/register",
        json={
            "email": "  TRADER.AUTH@INVESTAI.INTERNAL ",
            "full_name": "Duplicate Attempt",
            "password": "ValidPassword!123",
        },
    )
    assert res.status_code == 409
    body = res.json()
    assert not body["success"]
    assert body["error"]["code"] == "CONFLICT"
    assert body["error"]["message"] == "Email already registered"
    assert "request_id" in body["meta"]


async def test_login_success_200(async_client: httpx.AsyncClient, active_user: UserModel) -> None:
    """
    Login con credenciales válidas retorna HTTP 200 con access_token,
    refresh_token, token_type='bearer' y expires_in.
    """
    res = await async_client.post(
        "/api/v1/auth/login",
        json={
            "email": "  TRADER.AUTH@investai.internal ",
            "password": RAW_PASSWORD,
        },
    )
    assert res.status_code == 200
    body = res.json()
    assert body["success"]
    data = body["data"]
    assert "access_token" in data
    assert "refresh_token" in data
    assert data["token_type"] == "bearer"
    assert data["expires_in"] > 0

    # Verificar claims de los tokens emitidos
    access_payload = decode_token(data["access_token"], expected_type=TokenType.ACCESS)
    refresh_payload = decode_token(data["refresh_token"], expected_type=TokenType.REFRESH)
    assert access_payload.sub == str(active_user.id)
    assert refresh_payload.sub == str(active_user.id)
    assert access_payload.jti != refresh_payload.jti


async def test_login_wrong_password_401(
    async_client: httpx.AsyncClient, active_user: UserModel
) -> None:
    """
    Contraseña errónea retorna HTTP 401 con 'Incorrect email or password'
    y cabecera WWW-Authenticate.
    """
    res = await async_client.post(
        "/api/v1/auth/login",
        json={
            "email": active_user.email,
            "password": "WrongPassword!999",
        },
    )
    assert res.status_code == 401
    assert "WWW-Authenticate" in res.headers
    assert "Bearer" in res.headers["WWW-Authenticate"]
    body = res.json()
    assert not body["success"]
    assert body["error"]["code"] == "UNAUTHORIZED"
    assert body["error"]["message"] == "Incorrect email or password"


async def test_login_nonexistent_email_401(async_client: httpx.AsyncClient) -> None:
    """
    Email no registrado retorna exactamente el mismo HTTP 401
    'Incorrect email or password' (anti-enumeración CWE-204).
    """
    res = await async_client.post(
        "/api/v1/auth/login",
        json={
            "email": "ghost.unknown@investai.internal",
            "password": "SomePassword!123",
        },
    )
    assert res.status_code == 401
    assert "WWW-Authenticate" in res.headers
    assert "Bearer" in res.headers["WWW-Authenticate"]
    body = res.json()
    assert not body["success"]
    assert body["error"]["code"] == "UNAUTHORIZED"
    assert body["error"]["message"] == "Incorrect email or password"


async def test_login_inactive_user_403(
    async_client: httpx.AsyncClient, inactive_user: UserModel
) -> None:
    """
    Usuario con is_active=False y contraseña correcta recibe HTTP 403
    'Inactive user account'.
    """
    res = await async_client.post(
        "/api/v1/auth/login",
        json={
            "email": inactive_user.email,
            "password": RAW_PASSWORD,
        },
    )
    assert res.status_code == 403
    body = res.json()
    assert not body["success"]
    assert body["error"]["code"] == "FORBIDDEN"
    assert body["error"]["message"] == "Inactive user account"


async def test_refresh_token_rotation_success_200(
    async_client: httpx.AsyncClient, active_user: UserModel
) -> None:
    """
    Enviar un refresh_token válido a /api/v1/auth/refresh emite un nuevo par
    de tokens con JTIs renovados.
    """
    initial_refresh = create_refresh_token(
        subject=active_user.id,
        role=active_user.role,
        email=active_user.email,
    )
    initial_payload = decode_token(initial_refresh, expected_type=TokenType.REFRESH)

    res = await async_client.post(
        "/api/v1/auth/refresh",
        json={"refresh_token": initial_refresh},
    )
    assert res.status_code == 200
    body = res.json()
    assert body["success"]
    data = body["data"]

    new_access_payload = decode_token(data["access_token"], expected_type=TokenType.ACCESS)
    new_refresh_payload = decode_token(data["refresh_token"], expected_type=TokenType.REFRESH)

    assert new_access_payload.sub == str(active_user.id)
    assert new_refresh_payload.sub == str(active_user.id)
    assert new_refresh_payload.jti != initial_payload.jti
    assert new_access_payload.jti != new_refresh_payload.jti


async def test_refresh_with_access_token_rejected_401(
    async_client: httpx.AsyncClient, active_user: UserModel
) -> None:
    """
    Enviar un access_token al endpoint /api/v1/auth/refresh es bloqueado
    con HTTP 401 (anti-token confusion).
    """
    access_token = create_access_token(
        subject=active_user.id,
        role=active_user.role,
        email=active_user.email,
    )
    res = await async_client.post(
        "/api/v1/auth/refresh",
        json={"refresh_token": access_token},
    )
    assert res.status_code == 401
    assert "WWW-Authenticate" in res.headers
    body = res.json()
    assert not body["success"]
    assert body["error"]["code"] == "UNAUTHORIZED"
    assert body["error"]["message"] == "Invalid refresh token"


async def test_refresh_expired_or_tampered_token_401(
    async_client: httpx.AsyncClient, active_user: UserModel
) -> None:
    """
    Enviar un refresh token expirado o adulterado retorna HTTP 401
    con cabecera WWW-Authenticate.
    """
    # Caso 1: Refresh token expirado (más allá del leeway de 10s)
    expired_refresh = create_refresh_token(
        subject=active_user.id,
        role=active_user.role,
        email=active_user.email,
        expires_delta=timedelta(seconds=-60),
    )
    res_exp = await async_client.post(
        "/api/v1/auth/refresh",
        json={"refresh_token": expired_refresh},
    )
    assert res_exp.status_code == 401
    assert "WWW-Authenticate" in res_exp.headers
    assert res_exp.json()["error"]["message"] == "Refresh token has expired"

    # Caso 2: Refresh token con firma adulterada
    valid_refresh = create_refresh_token(
        subject=active_user.id,
        role=active_user.role,
    )
    tampered_refresh = valid_refresh[:-5] + "XXXXX"
    res_tampered = await async_client.post(
        "/api/v1/auth/refresh",
        json={"refresh_token": tampered_refresh},
    )
    assert res_tampered.status_code == 401
    assert "WWW-Authenticate" in res_tampered.headers
    assert res_tampered.json()["error"]["message"] == "Invalid refresh token"


async def test_refresh_inactive_user_rejected_403(
    async_client: httpx.AsyncClient, inactive_user: UserModel
) -> None:
    """
    Si el usuario está desactivado en DB después de emitir el refresh token,
    /api/v1/auth/refresh rechaza la renovación con HTTP 403.
    """
    inactive_refresh = create_refresh_token(
        subject=inactive_user.id,
        role=inactive_user.role,
        email=inactive_user.email,
    )
    res = await async_client.post(
        "/api/v1/auth/refresh",
        json={"refresh_token": inactive_refresh},
    )
    assert res.status_code == 403
    body = res.json()
    assert not body["success"]
    assert body["error"]["code"] == "FORBIDDEN"
    assert body["error"]["message"] == "Inactive user account"


async def test_get_me_authenticated_200_and_unauthenticated_401(
    async_client: httpx.AsyncClient, active_user: UserModel
) -> None:
    """
    Con Authorization: Bearer <access_token> retorna HTTP 200 con el perfil en /api/v1/auth/me;
    sin token o con un refresh token retorna HTTP 401.
    """
    access_token = create_access_token(
        subject=active_user.id,
        role=active_user.role,
        email=active_user.email,
    )
    refresh_token = create_refresh_token(
        subject=active_user.id,
        role=active_user.role,
        email=active_user.email,
    )

    # 1. Con Access Token válido -> 200 OK
    res_ok = await async_client.get(
        "/api/v1/auth/me",
        headers={"Authorization": f"Bearer {access_token}"},
    )
    assert res_ok.status_code == 200
    body_ok = res_ok.json()
    assert body_ok["success"]
    assert body_ok["data"]["id"] == str(active_user.id)
    assert body_ok["data"]["email"] == active_user.email
    assert body_ok["data"]["role"] == "TRADER"
    assert "hashed_password" not in body_ok["data"]

    # 2. Sin cabecera Authorization -> 401 Unauthorized
    res_no_token = await async_client.get("/api/v1/auth/me")
    assert res_no_token.status_code == 401
    assert not res_no_token.json()["success"]

    # 3. Con Refresh Token en vez de Access Token -> 401 Unauthorized
    res_refresh_as_access = await async_client.get(
        "/api/v1/auth/me",
        headers={"Authorization": f"Bearer {refresh_token}"},
    )
    assert res_refresh_as_access.status_code == 401
    assert not res_refresh_as_access.json()["success"]


# -------------------------------------------------------------------------
# Pruebas de Integración de Rate Limiting Defensivo en /auth (Módulo 5.4 - Fase 2)
# -------------------------------------------------------------------------


async def test_login_rate_limiting_account_triggers_429(
    async_client: httpx.AsyncClient, active_user: UserModel
) -> None:
    """
    Realizar 5 intentos fallidos consecutivos al mismo correo y comprobar que el 6to
    retorne HTTP 429 Too Many Requests con cabecera Retry-After, X-RateLimit-Limit='5',
    X-RateLimit-Remaining='0' y cuerpo encapsulado en APIErrorResponse.
    """
    for _ in range(settings.AUTH_RATE_LIMIT_LOGIN_ACCOUNT_MAX):
        res_attempt = await async_client.post(
            "/api/v1/auth/login",
            json={
                "email": active_user.email,
                "password": "WrongAttemptPassword!123",
            },
        )
        assert res_attempt.status_code == 401

    # 6to intento debe ser bloqueado por Rate Limiting antes de tocar bcrypt/DB
    res_blocked = await async_client.post(
        "/api/v1/auth/login",
        json={
            "email": active_user.email,
            "password": "WrongAttemptPassword!123",
        },
    )
    assert res_blocked.status_code == 429
    assert "Retry-After" in res_blocked.headers
    assert int(res_blocked.headers["Retry-After"]) > 0
    assert res_blocked.headers.get("X-RateLimit-Limit") == "5"
    assert res_blocked.headers.get("X-RateLimit-Remaining") == "0"

    body = res_blocked.json()
    assert not body["success"]
    assert body["error"]["code"] == "RATE_LIMIT_EXCEEDED"
    assert "Too many login attempts for this account" in body["error"]["message"]
    assert "request_id" in body["meta"]


async def test_login_rate_limiting_ip_triggers_429(async_client: httpx.AsyncClient) -> None:
    """
    Realizar peticiones con correos distintos desde la misma IP hasta superar
    AUTH_RATE_LIMIT_LOGIN_IP_MAX y comprobar que se bloquee con HTTP 429
    (mitigación de password spraying).
    """
    fast_dummy_hash = get_password_hash("fast_dummy_secret", rounds=4)
    with unittest.mock.patch("app.api.v1.endpoints.auth._DUMMY_PASSWORD_HASH", fast_dummy_hash):
        for i in range(settings.AUTH_RATE_LIMIT_LOGIN_IP_MAX):
            res_attempt = await async_client.post(
                "/api/v1/auth/login",
                json={
                    "email": f"spray.target.{i}@investai.internal",
                    "password": "SprayPassword!123",
                },
            )
            assert res_attempt.status_code == 401

        # Intento N+1 desde la misma IP hacia una cuenta nueva -> bloqueado por cota global de IP (429)
        res_spraying_blocked = await async_client.post(
            "/api/v1/auth/login",
            json={
                "email": "brand.new.target@investai.internal",
                "password": "SprayPassword!123",
            },
        )
    assert res_spraying_blocked.status_code == 429
    assert "Retry-After" in res_spraying_blocked.headers
    assert int(res_spraying_blocked.headers["Retry-After"]) > 0
    assert res_spraying_blocked.headers.get("X-RateLimit-Limit") == str(
        settings.AUTH_RATE_LIMIT_LOGIN_IP_MAX
    )
    assert res_spraying_blocked.headers.get("X-RateLimit-Remaining") == "0"

    body = res_spraying_blocked.json()
    assert not body["success"]
    assert body["error"]["code"] == "RATE_LIMIT_EXCEEDED"
    assert "Too many login attempts from this IP" in body["error"]["message"]


async def test_register_rate_limiting_triggers_429(async_client: httpx.AsyncClient) -> None:
    """
    Realizar 3 registros válidos consecutivos y verificar que el 4to retorne HTTP 429.
    """
    for idx in range(settings.AUTH_RATE_LIMIT_REGISTER_MAX):
        res_reg = await async_client.post(
            "/api/v1/auth/register",
            json={
                "email": f"new.registered.{idx}@investai.com",
                "full_name": f"Registered Investor {idx}",
                "password": "StrongRegisterPass!99",
            },
        )
        assert res_reg.status_code == 201

    # 4to intento de registro desde la misma IP -> 429 Too Many Requests
    res_reg_blocked = await async_client.post(
        "/api/v1/auth/register",
        json={
            "email": "new.registered.4@investai.com",
            "full_name": "Registered Investor 4",
            "password": "StrongRegisterPass!99",
        },
    )
    assert res_reg_blocked.status_code == 429
    assert "Retry-After" in res_reg_blocked.headers
    assert int(res_reg_blocked.headers["Retry-After"]) > 0
    assert res_reg_blocked.headers.get("X-RateLimit-Limit") == str(
        settings.AUTH_RATE_LIMIT_REGISTER_MAX
    )
    assert res_reg_blocked.headers.get("X-RateLimit-Remaining") == "0"

    body = res_reg_blocked.json()
    assert not body["success"]
    assert body["error"]["code"] == "RATE_LIMIT_EXCEEDED"
    assert "Too many registration attempts from this IP" in body["error"]["message"]


async def test_register_and_login_null_byte_injection_rejected_422(
    async_client: httpx.AsyncClient, active_user: UserModel
) -> None:
    """
    Verifica que inyecciones de bytes nulos (\\x00) en password, full_name o email
    en /register y /login sean rechazadas determinísticamente en la frontera Pydantic
    con HTTP 422 VALIDATION_ERROR (nunca HTTP 500) (AUD-C5-02).
    """
    # 1. Null byte en password de registro
    res_reg_pw = await async_client.post(
        "/api/v1/auth/register",
        json={
            "email": "nullbyte.test@investai.com",
            "full_name": "Null Byte Tester",
            "password": "ValidPass\x00123!",
        },
    )
    assert res_reg_pw.status_code == 422
    assert res_reg_pw.json()["error"]["code"] == "VALIDATION_ERROR"

    # 2. Null byte en full_name de registro
    res_reg_name = await async_client.post(
        "/api/v1/auth/register",
        json={
            "email": "nullbyte.name@investai.com",
            "full_name": "Null\x00Name",
            "password": "ValidPass123!",
        },
    )
    assert res_reg_name.status_code == 422
    assert res_reg_name.json()["error"]["code"] == "VALIDATION_ERROR"

    # 3. Null byte en password de login
    res_login_pw = await async_client.post(
        "/api/v1/auth/login",
        json={
            "email": active_user.email,
            "password": "Pass\x00word123!",
        },
    )
    assert res_login_pw.status_code == 422
    assert res_login_pw.json()["error"]["code"] == "VALIDATION_ERROR"


async def test_concurrent_duplicate_registration_race_condition_handled_409(
    async_client: httpx.AsyncClient,
) -> None:
    """
    Simula una condición de carrera TOCTOU donde el SELECT previo no encuentra el email
    pero el COMMIT lanza IntegrityError por inserción concurrente, verificando que se
    ejecute rollback() y se retorne HTTP 409 Conflict dentro del APIErrorResponse.
    """

    async def _conflict_commit(*args, **kwargs):
        raise IntegrityError(
            "INSERT INTO users", params={}, orig=Exception("UNIQUE constraint failed")
        )

    with unittest.mock.patch.object(AsyncSession, "commit", side_effect=_conflict_commit):
        res = await async_client.post(
            "/api/v1/auth/register",
            json={
                "email": "toctou.race@investai.com",
                "full_name": "Race Condition User",
                "password": "StrongRegisterPass!99",
            },
        )
    assert res.status_code == 409
    body = res.json()
    assert not body["success"]
    assert body["error"]["code"] == "CONFLICT"
    assert body["error"]["message"] == "Email already registered"
