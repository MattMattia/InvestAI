"""KEK provider backed by environment settings (Layer 3, L-02, T-1.1.7).

``SECRET_VAULT_KEKS`` holds ``kek_id:base64`` pairs separated by commas. Each ``kek_id`` is
``<prefix>-<fingerprint>``: an operator prefix (``[a-z0-9-]{1,15}``) and the first 8 bytes, in
lowercase hex, of ``HMAC-SHA256(KEK, "investai-secretvault-kcv-v1")``. The provider rejects an
id whose fingerprint does not match its key, so one id can never name two different keys.

Keys live wrapped in ``SecretBytes`` everywhere except inside ``_parse_kek_entries`` and
``generate_kek_entry`` (spec, "Decisiones de implementación"). Invalid configuration fails
closed with ``SecretVaultConfigurationError``, raised outside any ``except`` block (V5).
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import os
import re
from types import MappingProxyType
from typing import TYPE_CHECKING, NoReturn

from pydantic import SecretBytes

from app.services.ports.secret_vault import (
    SecretKeyUnavailableError,
    SecretVaultConfigurationError,
)

if TYPE_CHECKING:
    from app.core.config import Settings

__all__ = ["EnvKeyProvider", "generate_kek_entry", "kek_id_for"]

_KCV_LABEL = b"investai-secretvault-kcv-v1"
_FINGERPRINT_BYTES = 8
_KEK_BYTES = 32
_PREFIX_PATTERN = re.compile(r"[a-z0-9-]{1,15}")
_KEK_ID_PATTERN = re.compile(r"[a-z0-9-]{1,15}-[0-9a-f]{16}")
_INVALID_PREFIX_MSG = "prefix must match [a-z0-9-]{1,15}"


def _check_prefix(prefix: str) -> None:
    if not isinstance(prefix, str):
        raise TypeError("prefix must be str")
    if not _PREFIX_PATTERN.fullmatch(prefix):
        raise ValueError(_INVALID_PREFIX_MSG)


def kek_id_for(prefix: str, key: SecretBytes) -> str:
    """Return ``<prefix>-<fingerprint>`` for ``key``. The fingerprint is not secret."""
    _check_prefix(prefix)
    if not isinstance(key, SecretBytes):
        raise TypeError("key must be SecretBytes")
    fingerprint = hmac.new(key.get_secret_value(), _KCV_LABEL, hashlib.sha256).digest()
    return f"{prefix}-{fingerprint[:_FINGERPRINT_BYTES].hex()}"


def generate_kek_entry(prefix: str) -> str:
    """Generate a new KEK and return ``kek_id:base64`` ready for ``SECRET_VAULT_KEKS``.

    Operator tool only (never used to encrypt or decrypt). The prefix is checked before the key
    exists, so a ``ValueError`` leaves no key in this frame.
    """
    _check_prefix(prefix)
    key = SecretBytes(os.urandom(_KEK_BYTES))
    return f"{kek_id_for(prefix, key)}:{base64.b64encode(key.get_secret_value()).decode()}"


def _parse_kek_entries(raw: str) -> tuple[list[tuple[str, SecretBytes]] | None, str | None]:
    """Split ``SECRET_VAULT_KEKS`` into ``(kek_id, key)`` pairs, or return the violated rule.

    The only function besides ``generate_kek_entry`` with clear key material in its locals. It
    never raises on bad input (only ``binascii.Error`` is caught), and it returns before the
    caller raises, so its frame never reaches a traceback.
    """
    if not raw.isascii():
        return None, "SECRET_VAULT_KEKS must be ASCII"
    entries: list[tuple[str, SecretBytes]] = []
    for item in raw.split(","):
        kek_id, separator, encoded = item.partition(":")
        if not separator or not kek_id or not encoded:
            return None, "each SECRET_VAULT_KEKS entry must be <kek_id>:<base64 key>"
        try:
            entries.append((kek_id, SecretBytes(base64.b64decode(encoded, validate=True))))
        except binascii.Error:
            return None, "each KEK must be standard base64 with padding and no whitespace"
    return entries, None


def _fail(rule: str) -> NoReturn:
    raise SecretVaultConfigurationError(rule) from None


class EnvKeyProvider:
    """``KeyProvider`` loaded from ``SECRET_VAULT_KEKS`` and ``SECRET_VAULT_ACTIVE_KEK_ID``.

    Build it with ``from_settings``. It refuses ``pickle``, ``copy`` and ``deepcopy``.
    """

    __slots__ = ("_active_kek_id", "_keys")

    def __init__(self, keys: dict[str, SecretBytes], active_kek_id: str) -> None:
        self._keys = MappingProxyType(dict(keys))
        self._active_kek_id = active_kek_id

    @classmethod
    def from_settings(cls, settings: Settings) -> EnvKeyProvider:
        """Validate the configuration and build the provider; fail closed on any violation."""
        if settings.SECRET_VAULT_KEKS is None or not settings.SECRET_VAULT_KEKS.get_secret_value():
            _fail("SECRET_VAULT_KEKS is not set")
        active_kek_id = settings.SECRET_VAULT_ACTIVE_KEK_ID
        if not active_kek_id:
            _fail("SECRET_VAULT_ACTIVE_KEK_ID is not set")
        entries, problem = _parse_kek_entries(settings.SECRET_VAULT_KEKS.get_secret_value())
        if entries is None:
            _fail(problem or "SECRET_VAULT_KEKS is invalid")
        keys: dict[str, SecretBytes] = {}
        fingerprints: set[str] = set()
        for kek_id, key in entries:
            if not _KEK_ID_PATTERN.fullmatch(kek_id):
                _fail("each kek_id must have the form <prefix>-<16 lowercase hex fingerprint>")
            if len(key.get_secret_value()) != _KEK_BYTES:
                _fail("each KEK must decode to exactly 32 bytes")
            if kek_id in keys:
                _fail("each kek_id must appear only once in SECRET_VAULT_KEKS")
            prefix, _, fingerprint = kek_id.rpartition("-")
            if not hmac.compare_digest(kek_id_for(prefix, key), kek_id):
                _fail("a kek_id fingerprint does not match its KEK")
            if fingerprint in fingerprints:
                _fail("the same KEK must not appear under two kek_ids")
            keys[kek_id] = key
            fingerprints.add(fingerprint)
        if active_kek_id not in keys:
            _fail("SECRET_VAULT_ACTIVE_KEK_ID must name a KEK in SECRET_VAULT_KEKS")
        return cls(keys, active_kek_id)

    @property
    def active_kek_id(self) -> str:
        return self._active_kek_id

    @property
    def kek_ids(self) -> frozenset[str]:
        return frozenset(self._keys)

    def get_kek(self, kek_id: str) -> SecretBytes:
        key = self._keys.get(kek_id)
        if key is None:
            raise SecretKeyUnavailableError(kek_id)
        return key

    def __repr__(self) -> str:
        return f"EnvKeyProvider(active_kek_id={self._active_kek_id!r}, kek_count={len(self._keys)})"

    __str__ = __repr__

    def __reduce__(self) -> NoReturn:
        raise TypeError("EnvKeyProvider cannot be pickled or copied")
