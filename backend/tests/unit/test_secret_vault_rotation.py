"""KEK rotation primitives: rewrap and kek_id_of (L-02, T-1.1.7, V4)."""

from __future__ import annotations

import os
import uuid
from typing import Any

import pytest
from app.services.ports.secret_vault import (
    SecretContext,
    SecretDecryptionError,
    SecretKeyUnavailableError,
    SecretVaultConfigurationError,
)
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from pydantic import SecretStr

from tests.unit.secret_vault_helpers import blob_regions, build_v1_blob

pytestmark = pytest.mark.unit

UNCONFIGURED_KEK_ID = "kc-" + "0" * 16


def _secret() -> SecretStr:
    return SecretStr("S3NT-" + uuid.uuid4().hex)


def _flip(blob: bytes, index: int) -> bytes:
    mutated = bytearray(blob)
    mutated[index] ^= 0x01
    return bytes(mutated)


def _unconfigured_blob(context: Any) -> bytes:
    plaintext = ("S3NT-" + uuid.uuid4().hex).encode("utf-8")
    return build_v1_blob(
        UNCONFIGURED_KEK_ID, AESGCM.generate_key(bit_length=256), plaintext, context
    )


def test_rewrap_moves_blob_to_active_kek(
    vault: Any, previous_vault: Any, context: Any, kek_material: Any
) -> None:
    secret = _secret()
    old_blob = previous_vault.encrypt(secret, context)

    new_blob = vault.rewrap(old_blob, context)

    assert vault.kek_id_of(old_blob) == kek_material.old_id
    assert vault.kek_id_of(new_blob) == kek_material.new_id
    assert vault.decrypt(new_blob, context).get_secret_value() == secret.get_secret_value()


def test_rewrap_keeps_data_nonce_and_ciphertext(
    vault: Any, previous_vault: Any, context: Any
) -> None:
    old_blob = previous_vault.encrypt(_secret(), context)

    new_blob = vault.rewrap(old_blob, context)

    old_regions, new_regions = blob_regions(old_blob), blob_regions(new_blob)
    for region in ("version", "kek_id_len", "data_nonce", "ciphertext"):
        assert new_blob[new_regions[region]] == old_blob[old_regions[region]]
    for region in ("kek_id", "wrap_nonce", "wrapped_dek"):
        assert new_blob[new_regions[region]] != old_blob[old_regions[region]]


def test_rewrap_is_noop_on_active_kek(vault: Any, context: Any, kek_material: Any) -> None:
    blob = vault.encrypt(_secret(), context)

    assert vault.rewrap(blob, context) == blob
    assert vault.kek_id_of(blob) == kek_material.new_id


@pytest.mark.parametrize("source", ["previous", "active"])
@pytest.mark.parametrize("tamper", ["wrap_nonce", "wrapped_dek", "context"])
def test_rewrap_rejects_tampered_envelope(
    vault: Any, previous_vault: Any, context: Any, source: str, tamper: str
) -> None:
    writer = previous_vault if source == "previous" else vault
    blob = writer.encrypt(_secret(), context)
    rewrap_context = context
    if tamper == "context":
        rewrap_context = SecretContext(context.table, str(uuid.uuid4()), context.field)
    else:
        blob = _flip(blob, blob_regions(blob)[tamper].start)

    with pytest.raises(SecretDecryptionError):
        vault.rewrap(blob, rewrap_context)


def test_rewrap_preserves_ciphertext_tampering_for_decrypt(
    vault: Any, previous_vault: Any, context: Any
) -> None:
    blob = previous_vault.encrypt(_secret(), context)
    tampered = _flip(blob, blob_regions(blob)["ciphertext"].start)

    rewrapped = vault.rewrap(tampered, context)

    with pytest.raises(SecretDecryptionError):
        vault.decrypt(rewrapped, context)


def test_rewrap_with_unconfigured_kek_raises_key_unavailable(vault: Any, context: Any) -> None:
    with pytest.raises(SecretKeyUnavailableError):
        vault.rewrap(_unconfigured_blob(context), context)


def test_expected_active_kek_id_mismatch_aborts(
    vault: Any, previous_vault: Any, context: Any, kek_material: Any
) -> None:
    old_blob = previous_vault.encrypt(_secret(), context)

    with pytest.raises(SecretVaultConfigurationError):
        vault.rewrap(old_blob, context, expected_active_kek_id=kek_material.old_id)
    with pytest.raises(SecretVaultConfigurationError):
        vault.rewrap(b"\x07malformed", context, expected_active_kek_id=kek_material.old_id)

    rewrapped = vault.rewrap(old_blob, context, expected_active_kek_id=kek_material.new_id)

    assert vault.kek_id_of(rewrapped) == kek_material.new_id


def test_previous_kek_decrypts_while_configured(
    vault: Any, previous_vault: Any, context: Any
) -> None:
    secret = _secret()

    blob = previous_vault.encrypt(secret, context)

    assert vault.decrypt(blob, context).get_secret_value() == secret.get_secret_value()


def test_kek_id_of_returns_header_id(
    vault: Any, previous_vault: Any, context: Any, kek_material: Any, recording_aesgcm: Any
) -> None:
    new_blob = vault.encrypt(_secret(), context)
    old_blob = previous_vault.encrypt(_secret(), context)
    unconfigured_blob = _unconfigured_blob(context)
    recording_aesgcm.clear()

    ids = [vault.kek_id_of(blob) for blob in (new_blob, old_blob, unconfigured_blob)]

    assert ids == [kek_material.new_id, kek_material.old_id, UNCONFIGURED_KEK_ID]
    assert recording_aesgcm.keys == []
    assert recording_aesgcm.deks == []


@pytest.mark.parametrize(
    "mangle",
    [
        lambda b: b"",
        lambda b: b[:1],
        lambda b: bytes([0x02]) + b[1:],
        lambda b: b[:1] + bytes([0]) + b[2:],
        lambda b: b[:1] + bytes([33]) + b[2:],
        lambda b: b[:2] + b"_" + b[3:],
        lambda b: b[: blob_regions(b)["ciphertext"].start + 16],
        lambda b: b[: blob_regions(b)["ciphertext"].start] + os.urandom(4113),
    ],
    ids=[
        "empty",
        "version-only",
        "version-2",
        "kek-id-len-0",
        "kek-id-len-33",
        "bad-kek-id-char",
        "ciphertext-16-bytes",
        "ciphertext-4113-bytes",
    ],
)
def test_kek_id_of_rejects_malformed_blobs(vault: Any, context: Any, mangle) -> None:
    blob = mangle(vault.encrypt(_secret(), context))

    with pytest.raises(SecretDecryptionError):
        vault.kek_id_of(blob)
