"""SecretVault port (Layer 2): contracts, context and errors (L-02, T-1.1.7).

Spec: ``docs/designs/L-02-secretvault.md``. Error messages never carry key material, plaintext
or blob bytes; the only value a message may hold is a ``kek_id``, which is not secret (V5).
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Protocol

from pydantic import SecretBytes, SecretStr

from app.core.security import SecurityError

__all__ = [
    "KeyProvider",
    "SecretContext",
    "SecretDecryptionError",
    "SecretKeyUnavailableError",
    "SecretVaultConfigurationError",
    "SecretVaultError",
    "SecretVaultPort",
]

_DECRYPTION_FAILED_MSG = "Secret could not be decrypted"
_NAME_PATTERN = re.compile(r"[a-z][a-z0-9_]{0,62}")
_ROW_ID_PATTERN = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")


class SecretVaultError(SecurityError):
    """Base class for every SecretVault error."""


class SecretDecryptionError(SecretVaultError):
    """Any integrity failure: one type and one fixed message, so there is no oracle."""

    def __init__(self) -> None:
        super().__init__(_DECRYPTION_FAILED_MSG)

    def __reduce__(self) -> tuple[type[SecretDecryptionError], tuple[()]]:
        return type(self), ()


class SecretKeyUnavailableError(SecretVaultError):
    """A well-formed ``kek_id`` that this process has not configured."""

    def __init__(self, kek_id: str) -> None:
        super().__init__(f"KEK not configured: {kek_id}")
        self.kek_id = kek_id

    def __reduce__(self) -> tuple[type[SecretKeyUnavailableError], tuple[str]]:
        return type(self), (self.kek_id,)


class SecretVaultConfigurationError(SecretVaultError):
    """Invalid KEK configuration, or an ``expected_active_kek_id`` that does not match."""


@dataclass(frozen=True, slots=True)
class SecretContext:
    """Logical location of a secret, used as AAD: ``(table, row_id, field)``.

    ``table`` and ``field`` are logical constants declared by the consumer; ``row_id`` must be
    a canonical lowercase UUID string, as ``str(uuid.uuid4())`` produces. Nothing is normalized.
    """

    table: str
    row_id: str
    field: str

    def __post_init__(self) -> None:
        for name in ("table", "row_id", "field"):
            if not isinstance(getattr(self, name), str):
                raise TypeError(f"{name} must be str")
        if not _NAME_PATTERN.fullmatch(self.table):
            raise ValueError("table must match [a-z][a-z0-9_]{0,62}")
        if not _ROW_ID_PATTERN.fullmatch(self.row_id):
            raise ValueError("row_id must be a canonical lowercase UUID")
        if not _NAME_PATTERN.fullmatch(self.field):
            raise ValueError("field must match [a-z][a-z0-9_]{0,62}")


class KeyProvider(Protocol):
    """Source of KEKs. ``get_kek`` raises ``SecretKeyUnavailableError`` for unknown ids."""

    @property
    def active_kek_id(self) -> str: ...

    @property
    def kek_ids(self) -> frozenset[str]: ...

    def get_kek(self, kek_id: str) -> SecretBytes: ...


class SecretVaultPort(Protocol):
    """Authenticated envelope encryption of short secrets bound to a ``SecretContext``."""

    def encrypt(self, secret: SecretStr, context: SecretContext) -> bytes: ...

    def decrypt(self, blob: bytes, context: SecretContext) -> SecretStr: ...

    def rewrap(
        self,
        blob: bytes,
        context: SecretContext,
        *,
        expected_active_kek_id: str | None = None,
    ) -> bytes: ...

    def kek_id_of(self, blob: bytes) -> str: ...
