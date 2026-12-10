"""Fixtures for the SecretVault unit tests (L-02, T-1.1.7).

The new modules are imported inside each fixture: a top-level import would break collection of
every unit test until the adapter exists. Keys are generated at runtime; no file holds a key,
a test vector or a literal blob.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from types import SimpleNamespace
from typing import Any, Literal

import pytest

from tests.unit.secret_vault_helpers import format_keks


@pytest.fixture(scope="module")
def kek_material() -> SimpleNamespace:
    """Two runtime KEKs: prefix ``ka`` is the new one, prefix ``kb`` the old one."""
    from app.infrastructure.security.key_provider import kek_id_for
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    from pydantic import SecretBytes

    new_key = AESGCM.generate_key(bit_length=256)
    old_key = AESGCM.generate_key(bit_length=256)
    new_id = kek_id_for("ka", SecretBytes(new_key))
    old_id = kek_id_for("kb", SecretBytes(old_key))
    return SimpleNamespace(new_id=new_id, old_id=old_id, by_id={new_id: new_key, old_id: old_key})


@pytest.fixture(scope="module")
def make_settings() -> Callable[[str | None, str | None], Any]:
    """Build ``Settings`` without reading ``.env`` and with both vault variables pinned."""
    from app.core.config import Settings

    def _make(keks: str | None, active_kek_id: str | None) -> Any:
        return Settings(
            _env_file=None,
            SECRET_VAULT_KEKS=keks,
            SECRET_VAULT_ACTIVE_KEK_ID=active_kek_id,
        )

    return _make


class _FakeKeyProvider:
    """Test ``KeyProvider`` that does not check fingerprints."""

    def __init__(self, keys: dict[str, bytes], active_kek_id: str) -> None:
        from pydantic import SecretBytes

        self._keys = {kek_id: SecretBytes(key) for kek_id, key in keys.items()}
        self._active_kek_id = active_kek_id

    @property
    def active_kek_id(self) -> str:
        return self._active_kek_id

    @property
    def kek_ids(self) -> frozenset[str]:
        return frozenset(self._keys)

    def get_kek(self, kek_id: str) -> Any:
        from app.services.ports.secret_vault import SecretKeyUnavailableError

        key = self._keys.get(kek_id)
        if key is None:
            raise SecretKeyUnavailableError(kek_id)
        return key

    def __repr__(self) -> str:
        return "_FakeKeyProvider()"


@pytest.fixture(scope="module")
def fake_key_provider() -> Callable[[dict[str, bytes], str], _FakeKeyProvider]:
    return _FakeKeyProvider


@pytest.fixture(scope="module")
def context() -> Any:
    from app.services.ports.secret_vault import SecretContext

    return SecretContext("broker_connections", str(uuid.uuid4()), "api_secret")


def _build_vault(make_settings: Callable[..., Any], kek_material: SimpleNamespace, active: str):
    from app.infrastructure.security.key_provider import EnvKeyProvider
    from app.infrastructure.security.secret_vault import AesGcmSecretVault

    settings = make_settings(format_keks(kek_material.by_id), active)
    return AesGcmSecretVault(EnvKeyProvider.from_settings(settings))


@pytest.fixture(scope="module")
def vault(make_settings: Callable[..., Any], kek_material: SimpleNamespace) -> Any:
    """Vault with both KEKs configured and the ``ka`` KEK active."""
    return _build_vault(make_settings, kek_material, kek_material.new_id)


@pytest.fixture(scope="module")
def previous_vault(make_settings: Callable[..., Any], kek_material: SimpleNamespace) -> Any:
    """Vault with both KEKs configured and the old ``kb`` KEK active."""
    return _build_vault(make_settings, kek_material, kek_material.old_id)


class _AesGcmRecorder:
    """Captures every key given to ``AESGCM`` and can inject failures into ``decrypt``."""

    def __init__(self, kek_values: frozenset[bytes]) -> None:
        self.keys: list[bytes] = []
        self.deks: list[bytes] = []
        self.fail_on: Literal["unwrap", "data"] | None = None
        self._kek_values = kek_values

    def clear(self) -> None:
        self.keys.clear()
        self.deks.clear()

    def is_kek(self, key: bytes) -> bool:
        return key in self._kek_values

    def __repr__(self) -> str:
        return f"_AesGcmRecorder(captured={len(self.keys)}, fail_on={self.fail_on!r})"


@pytest.fixture
def recording_aesgcm(
    monkeypatch: pytest.MonkeyPatch, kek_material: SimpleNamespace
) -> _AesGcmRecorder:
    """Replace ``AESGCM`` in the adapter module with a recording wrapper around the real class."""
    from app.infrastructure.security import secret_vault as secret_vault_module

    real_aesgcm = secret_vault_module.AESGCM
    recorder = _AesGcmRecorder(frozenset(kek_material.by_id.values()))

    class _RecordingAesGcm:
        def __init__(self, key: bytes) -> None:
            recorder.keys.append(bytes(key))
            self._is_kek = recorder.is_kek(bytes(key))
            self._real = real_aesgcm(key)

        @staticmethod
        def generate_key(bit_length: int) -> bytes:
            key = real_aesgcm.generate_key(bit_length=bit_length)
            recorder.deks.append(key)
            return key

        def encrypt(self, nonce: bytes, data: bytes, associated_data: bytes | None) -> bytes:
            return self._real.encrypt(nonce, data, associated_data)

        def decrypt(self, nonce: bytes, data: bytes, associated_data: bytes | None) -> bytes:
            if recorder.fail_on == "unwrap" and self._is_kek:
                raise RuntimeError("injected failure while unwrapping")
            if recorder.fail_on == "data" and not self._is_kek:
                raise RuntimeError("injected failure while decrypting data")
            return self._real.decrypt(nonce, data, associated_data)

        def __repr__(self) -> str:
            return "_RecordingAesGcm()"

    monkeypatch.setattr(secret_vault_module, "AESGCM", _RecordingAesGcm)
    return recorder
