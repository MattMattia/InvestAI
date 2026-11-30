"""
Suite de pruebas de integración para persistencia relacional de usuarios (Módulo 5.1 - Fase 1).
Verifica el ciclo de vida asíncrono sobre el harness compartido de ``tests/conftest.py``
(PostgreSQL con ``TEST_DATABASE_URL``; si no, SQLite en memoria, ADR-0007),
defaults relacionales, restricciones de unicidad de email, mapeo canónico a UserResponse
y consultas por email y UUID.
"""

import uuid
from datetime import UTC, datetime

import pytest
from app.core.security import get_password_hash, verify_password
from app.infrastructure.db.models.user import UserModel
from app.schemas.user import UserCreate, UserResponse, UserRole
from pydantic import SecretStr
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

pytestmark = pytest.mark.integration

SessionFactory = async_sessionmaker[AsyncSession]


async def test_user_creation_and_defaults_persistence(session_factory: SessionFactory) -> None:
    """Valida inserción, autogeneración de UUID, timestamps UTC y defaults relacionales."""
    async with session_factory() as session:
        new_user = UserModel(
            email="default.user@investai.com",
            hashed_password="bcrypt_hash_placeholder_123",
            full_name="Default Settings User",
        )
        session.add(new_user)
        await session.commit()
        user_id = new_user.id

    # Verificar en nueva sesión limpia
    async with session_factory() as session:
        stmt = select(UserModel).where(UserModel.id == user_id)
        result = await session.execute(stmt)
        persisted = result.scalar_one_or_none()

        assert persisted is not None
        assert persisted.email == "default.user@investai.com"
        assert persisted.full_name == "Default Settings User"
        assert persisted.is_active is True
        assert persisted.role == UserRole.VIEWER
        assert isinstance(persisted.id, uuid.UUID)
        assert isinstance(persisted.created_at, datetime)
        assert isinstance(persisted.updated_at, datetime)


async def test_user_model_to_user_response_mapping(session_factory: SessionFactory) -> None:
    """Valida que un UserModel persistido se mapee de forma limpia y canónica a UserResponse."""
    async with session_factory() as session:
        user = UserModel(
            email="mapped.trader@investai.com",
            hashed_password="secret_argon_hash_xyz",
            full_name="Mapping Test Trader",
            role=UserRole.TRADER,
        )
        session.add(user)
        await session.commit()

        # Mapeo a DTO público
        response_dto = UserResponse.model_validate(user)

        assert response_dto.email == "mapped.trader@investai.com"
        assert response_dto.full_name == "Mapping Test Trader"
        assert response_dto.role == UserRole.TRADER
        assert response_dto.is_active is True
        assert isinstance(response_dto.id, uuid.UUID)
        assert response_dto.id == user.id
        assert response_dto.created_at.tzinfo == UTC
        assert response_dto.updated_at.tzinfo == UTC

        # Verificar que el DTO jamás contenga hash ni contraseña
        dto_dict = response_dto.model_dump()
        assert "hashed_password" not in dto_dict
        assert "password" not in dto_dict


async def test_unique_email_constraint_violation(session_factory: SessionFactory) -> None:
    """Valida que insertar dos usuarios con el mismo email arroje IntegrityError."""
    email = "unique.investor@investai.com"

    # 1. Primer usuario se inserta con éxito
    async with session_factory() as session:
        session.add(UserModel(email=email, hashed_password="hash_user_1", full_name="Investor One"))
        await session.commit()

    # 2. Segundo usuario con idéntico email viola la restricción única
    async with session_factory() as session:
        session.add(
            UserModel(
                email=email,
                hashed_password="hash_user_2",
                full_name="Investor Two Duplicate",
            )
        )
        with pytest.raises(IntegrityError):
            await session.commit()


async def test_case_insensitive_and_normalized_email_lookup(
    session_factory: SessionFactory,
) -> None:
    """Valida búsqueda insensible a mayúsculas utilizando funciones SQL estándar."""
    async with session_factory() as session:
        session.add(
            UserModel(
                email="alpha.trader@investai.com",
                hashed_password="hash_alpha_trader",
                full_name="Alpha Trader",
            )
        )
        await session.commit()

    async with session_factory() as session:
        query_email = "  ALPHA.TRADER@INVESTAI.COM  ".strip().lower()
        stmt = select(UserModel).where(func.lower(UserModel.email) == query_email)
        result = await session.execute(stmt)
        found = result.scalar_one_or_none()

        assert found is not None
        assert found.email == "alpha.trader@investai.com"
        assert found.full_name == "Alpha Trader"


async def test_user_update_lifecycle(session_factory: SessionFactory) -> None:
    """Valida actualización de perfil y cambio de rol a ADMIN."""
    async with session_factory() as session:
        user = UserModel(
            email="admin.candidate@investai.com",
            hashed_password="initial_hashed_pw",
            full_name="Promoted User",
            role=UserRole.VIEWER,
        )
        session.add(user)
        await session.commit()
        user_id = user.id

    # Modificación
    async with session_factory() as session:
        stmt = select(UserModel).where(UserModel.id == user_id)
        result = await session.execute(stmt)
        target = result.scalar_one()

        target.role = UserRole.ADMIN
        target.full_name = "Super Admin User"
        await session.commit()

    # Comprobación de persistencia
    async with session_factory() as session:
        stmt = select(UserModel).where(UserModel.id == user_id)
        result = await session.execute(stmt)
        updated = result.scalar_one()

        assert updated.role == UserRole.ADMIN
        assert updated.full_name == "Super Admin User"


async def test_user_registration_and_password_verification_lifecycle(
    session_factory: SessionFactory,
) -> None:
    """
    Valida el flujo integral E2E de registro con UserCreate (SecretStr),
    hashing criptográfico con bcrypt, persistencia en base de datos
    y verificación de contraseña positiva y negativa.
    """
    user_create = UserCreate(
        email="crypto.trader@investai.com",
        full_name="Crypto Trader Pro",
        password=SecretStr("StrongP@ssw0rd2026!"),
        role=UserRole.TRADER,
    )

    # Generar hash mediante get_password_hash
    hashed = get_password_hash(user_create.password)

    async with session_factory() as session:
        user_model = UserModel(
            email=user_create.email,
            hashed_password=hashed,
            full_name=user_create.full_name,
            role=user_create.role,
            is_active=user_create.is_active,
        )
        session.add(user_model)
        await session.commit()
        user_id = user_model.id

    # Recuperar el usuario de la base de datos y verificar credenciales
    async with session_factory() as session:
        stmt = select(UserModel).where(UserModel.id == user_id)
        result = await session.execute(stmt)
        retrieved_user = result.scalar_one_or_none()

        assert retrieved_user is not None
        assert retrieved_user.email == "crypto.trader@investai.com"

        # Verificación positiva con la contraseña original (SecretStr)
        assert verify_password(user_create.password, retrieved_user.hashed_password) is True

        # Verificación negativa con contraseña errónea
        assert verify_password("wrong_password", retrieved_user.hashed_password) is False
