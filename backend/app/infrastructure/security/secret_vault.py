"""AES-256-GCM envelope encryption adapter for the SecretVault port (Layer 3, L-02, T-1.1.7).

Blob format, version 1 (spec ``docs/designs/L-02-secretvault.md``)::

    version (1) | kek_id_len (1) | kek_id (1-32, [a-z0-9-]) | wrap_nonce (12)
    | wrapped_dek (48) | data_nonce (12) | ciphertext (n + 16, 1 <= n <= 4096)

- Data AAD: ``version || encoded_context`` (no ``kek_id``, so rewrapping keeps the data tag).
- Wrap AAD: ``version || kek_id_len || kek_id || encoded_context``.

Leak discipline (V3, V5): KEKs, DEKs and plaintext stay wrapped in ``SecretBytes`` and are
unwrapped only inside the expression that calls ``AESGCM``. Helpers that may fail with sensitive
material in scope return ``None`` instead of raising, and public methods raise their own errors
outside any ``except`` block, so ``__cause__`` and ``__context__`` stay ``None``. The vault never
logs. ``AESGCM`` is a module global, instantiated per operation, so tests can replace it.
"""

from __future__ import annotations

import os
import re
from typing import NamedTuple, NoReturn

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from pydantic import SecretBytes, SecretStr

from app.services.ports.secret_vault import (
    KeyProvider,
    SecretContext,
    SecretDecryptionError,
    SecretVaultConfigurationError,
)

__all__ = ["AesGcmSecretVault", "encode_context"]

_VERSION = 0x01
_VERSION_BYTE = bytes([_VERSION])
_NONCE_BYTES = 12
_DEK_BITS = 256
_WRAPPED_DEK_BYTES = 48
_TAG_BYTES = 16
_MAX_SECRET_BYTES = 4096
_MIN_CIPHERTEXT_BYTES = 1 + _TAG_BYTES
_MAX_CIPHERTEXT_BYTES = _MAX_SECRET_BYTES + _TAG_BYTES
_FIXED_BODY_BYTES = _NONCE_BYTES + _WRAPPED_DEK_BYTES + _NONCE_BYTES
_KEK_ID_PATTERN = re.compile(rb"[a-z0-9-]{1,32}")


class _ParsedBlob(NamedTuple):
    header: bytes
    kek_id: str
    wrap_nonce: bytes
    wrapped_dek: bytes
    data_nonce: bytes
    ciphertext: bytes


def encode_context(table: str, row_id: str, field: str) -> bytes:
    """Length-prefixed (2-byte big-endian) UTF-8 encoding of the context. Does not validate."""
    parts = (table.encode("utf-8"), row_id.encode("utf-8"), field.encode("utf-8"))
    return b"".join(len(part).to_bytes(2, "big") + part for part in parts)


def _encoded(context: SecretContext) -> bytes:
    return encode_context(context.table, context.row_id, context.field)


def _parse_blob(blob: bytes) -> _ParsedBlob | None:
    """Strict v1 parse of the header and total length; ``None`` on any violation."""
    if len(blob) < 2 or blob[0] != _VERSION:
        return None
    kek_id_len = blob[1]
    header_end = 2 + kek_id_len
    ciphertext_bytes = len(blob) - header_end - _FIXED_BODY_BYTES
    if not 1 <= kek_id_len <= 32:
        return None
    if not _MIN_CIPHERTEXT_BYTES <= ciphertext_bytes <= _MAX_CIPHERTEXT_BYTES:
        return None
    if not _KEK_ID_PATTERN.fullmatch(blob, 2, header_end):
        return None
    wrapped_dek_start = header_end + _NONCE_BYTES
    data_nonce_start = wrapped_dek_start + _WRAPPED_DEK_BYTES
    ciphertext_start = data_nonce_start + _NONCE_BYTES
    return _ParsedBlob(
        header=blob[:header_end],
        kek_id=blob[2:header_end].decode("ascii"),
        wrap_nonce=blob[header_end:wrapped_dek_start],
        wrapped_dek=blob[wrapped_dek_start:data_nonce_start],
        data_nonce=blob[data_nonce_start:ciphertext_start],
        ciphertext=blob[ciphertext_start:],
    )


def _header(kek_id: str) -> bytes:
    raw_id = kek_id.encode("ascii", "replace")
    if not _KEK_ID_PATTERN.fullmatch(raw_id):
        raise SecretVaultConfigurationError("the active kek_id does not fit blob format v1")
    return _VERSION_BYTE + bytes([len(raw_id)]) + raw_id


def _encode_secret(secret: SecretStr) -> SecretBytes | None:
    try:
        return SecretBytes(secret.get_secret_value().encode("utf-8"))
    except UnicodeEncodeError:
        return None


def _wrap_dek(kek: SecretBytes, dek: SecretBytes, header: bytes, context: bytes) -> bytes:
    nonce = os.urandom(_NONCE_BYTES)
    return nonce + AESGCM(kek.get_secret_value()).encrypt(
        nonce, dek.get_secret_value(), header + context
    )


def _unwrap_dek(kek: SecretBytes, parsed: _ParsedBlob, context: bytes) -> SecretBytes | None:
    try:
        return SecretBytes(
            AESGCM(kek.get_secret_value()).decrypt(
                parsed.wrap_nonce, parsed.wrapped_dek, parsed.header + context
            )
        )
    except InvalidTag:
        return None


def _open_data(dek: SecretBytes, parsed: _ParsedBlob, context: bytes) -> SecretBytes | None:
    try:
        return SecretBytes(
            AESGCM(dek.get_secret_value()).decrypt(
                parsed.data_nonce, parsed.ciphertext, _VERSION_BYTE + context
            )
        )
    except InvalidTag:
        return None


def _decode_utf8(plaintext: SecretBytes) -> SecretStr | None:
    try:
        return SecretStr(plaintext.get_secret_value().decode("utf-8"))
    except UnicodeDecodeError:
        return None


def _decryption_failed() -> NoReturn:
    raise SecretDecryptionError() from None


def _require(value: object, expected: type | tuple[type, ...], message: str) -> None:
    if not isinstance(value, expected):
        raise TypeError(message)


class AesGcmSecretVault:
    """``SecretVaultPort`` over AES-256-GCM with a per-secret DEK wrapped by the active KEK.

    Refuses ``pickle``, ``copy`` and ``deepcopy``: each process builds its own vault.
    """

    __slots__ = ("_key_provider",)

    def __init__(self, key_provider: KeyProvider) -> None:
        self._key_provider = key_provider

    def encrypt(self, secret: SecretStr, context: SecretContext) -> bytes:
        _require(secret, SecretStr, "secret must be SecretStr")
        _require(context, SecretContext, "context must be SecretContext")
        plaintext = _encode_secret(secret)
        if plaintext is None:
            raise ValueError("secret must be encodable as UTF-8") from None
        size = len(plaintext.get_secret_value())
        if size == 0:
            raise ValueError("secret must not be empty")
        if size > _MAX_SECRET_BYTES:
            raise ValueError("secret must be at most 4096 bytes in UTF-8")
        kek_id = self._key_provider.active_kek_id
        header = _header(kek_id)
        kek = self._key_provider.get_kek(kek_id)
        encoded_context = _encoded(context)
        dek = SecretBytes(AESGCM.generate_key(bit_length=_DEK_BITS))
        data_nonce = os.urandom(_NONCE_BYTES)
        ciphertext = AESGCM(dek.get_secret_value()).encrypt(
            data_nonce, plaintext.get_secret_value(), _VERSION_BYTE + encoded_context
        )
        wrapped = _wrap_dek(kek, dek, header, encoded_context)
        return header + wrapped + data_nonce + ciphertext

    def decrypt(self, blob: bytes, context: SecretContext) -> SecretStr:
        _require(blob, bytes, "blob must be bytes")
        _require(context, SecretContext, "context must be SecretContext")
        parsed = _parse_blob(blob)
        if parsed is None:
            _decryption_failed()
        kek = self._key_provider.get_kek(parsed.kek_id)
        encoded_context = _encoded(context)
        dek = _unwrap_dek(kek, parsed, encoded_context)
        if dek is None:
            _decryption_failed()
        plaintext = _open_data(dek, parsed, encoded_context)
        if plaintext is None:
            _decryption_failed()
        secret = _decode_utf8(plaintext)
        if secret is None:
            _decryption_failed()
        return secret

    def rewrap(
        self,
        blob: bytes,
        context: SecretContext,
        *,
        expected_active_kek_id: str | None = None,
    ) -> bytes:
        _require(blob, bytes, "blob must be bytes")
        _require(context, SecretContext, "context must be SecretContext")
        _require(
            expected_active_kek_id,
            (str, type(None)),
            "expected_active_kek_id must be str or None",
        )
        active_kek_id = self._key_provider.active_kek_id
        if expected_active_kek_id is not None and expected_active_kek_id != active_kek_id:
            raise SecretVaultConfigurationError(
                "expected_active_kek_id does not match the active KEK of this process"
            )
        parsed = _parse_blob(blob)
        if parsed is None:
            _decryption_failed()
        blob_kek = self._key_provider.get_kek(parsed.kek_id)
        active_kek = self._key_provider.get_kek(active_kek_id)
        encoded_context = _encoded(context)
        dek = _unwrap_dek(blob_kek, parsed, encoded_context)
        if dek is None:
            _decryption_failed()
        if parsed.kek_id == active_kek_id:
            return blob
        header = _header(active_kek_id)
        wrapped = _wrap_dek(active_kek, dek, header, encoded_context)
        return header + wrapped + parsed.data_nonce + parsed.ciphertext

    def kek_id_of(self, blob: bytes) -> str:
        _require(blob, bytes, "blob must be bytes")
        parsed = _parse_blob(blob)
        if parsed is None:
            _decryption_failed()
        return parsed.kek_id

    def __repr__(self) -> str:
        return f"AesGcmSecretVault(key_provider={type(self._key_provider).__name__})"

    __str__ = __repr__

    def __reduce__(self) -> NoReturn:
        raise TypeError("AesGcmSecretVault cannot be pickled or copied")
