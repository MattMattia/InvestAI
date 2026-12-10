"""SecretVault encryption, tamper detection and error policy (L-02, T-1.1.7, V1-V3)."""

from __future__ import annotations

import copy
import os
import pickle
import uuid
from collections.abc import Callable
from typing import Any

import pytest
from app.infrastructure.security.secret_vault import AesGcmSecretVault, encode_context
from app.services.ports.secret_vault import (
    SecretContext,
    SecretDecryptionError,
    SecretKeyUnavailableError,
)
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from hypothesis import given, settings
from hypothesis import strategies as st
from pydantic import SecretStr

from tests.unit.secret_vault_helpers import assert_no_leak, blob_regions, build_v1_blob

pytestmark = pytest.mark.unit

DECRYPTION_MESSAGE = "Secret could not be decrypted"
UNCONFIGURED_KEK_ID = "kc-" + "0" * 16


def _secret() -> SecretStr:
    return SecretStr("S3NT-" + uuid.uuid4().hex)


def _flip(blob: bytes, index: int) -> bytes:
    mutated = bytearray(blob)
    mutated[index] ^= 0x01
    return bytes(mutated)


def _put(blob: bytes, index: int, value: int) -> bytes:
    mutated = bytearray(blob)
    mutated[index] = value
    return bytes(mutated)


def _replace_kek_id(blob: bytes, kek_id: str) -> bytes:
    region = blob_regions(blob)["kek_id"]
    assert len(kek_id) == region.stop - region.start
    return blob[: region.start] + kek_id.encode("ascii") + blob[region.stop :]


def _first(blob: bytes, region: str) -> int:
    return blob_regions(blob)[region].start


def _last(blob: bytes, region: str) -> int:
    return blob_regions(blob)[region].stop - 1


# Each tamper takes a blob wrapped with the active ``ka`` KEK and the KEK material.
_TAMPERS: dict[str, Callable[[bytes, Any], bytes]] = {
    "version": lambda b, _k: _flip(b, 0),
    "kek_id_len_zero": lambda b, _k: _put(b, 1, 0),
    "kek_id_len_33": lambda b, _k: _put(b, 1, 33),
    "kek_id_other_configured": lambda b, k: _replace_kek_id(b, k.old_id),
    "wrap_nonce": lambda b, _k: _flip(b, _first(b, "wrap_nonce")),
    "wrapped_dek_first": lambda b, _k: _flip(b, _first(b, "wrapped_dek")),
    "wrapped_dek_last": lambda b, _k: _flip(b, _last(b, "wrapped_dek")),
    "data_nonce": lambda b, _k: _flip(b, _first(b, "data_nonce")),
    "ciphertext_first": lambda b, _k: _flip(b, _first(b, "ciphertext")),
    "ciphertext_last": lambda b, _k: _flip(b, _last(b, "ciphertext")),
}


# --- Builders for every case that must end in SecretDecryptionError -------------------------


def _tamper_case(name: str) -> Callable[[pytest.FixtureRequest], tuple[Any, bytes, Any]]:
    def build(request: pytest.FixtureRequest) -> tuple[Any, bytes, Any]:
        vault = request.getfixturevalue("vault")
        context = request.getfixturevalue("context")
        material = request.getfixturevalue("kek_material")
        blob = vault.encrypt(_secret(), context)
        return vault, _TAMPERS[name](blob, material), context

    return build


def _truncated(request: pytest.FixtureRequest) -> tuple[Any, bytes, Any]:
    vault, context = request.getfixturevalue("vault"), request.getfixturevalue("context")
    return vault, vault.encrypt(_secret(), context)[:-1], context


def _extended(request: pytest.FixtureRequest) -> tuple[Any, bytes, Any]:
    vault, context = request.getfixturevalue("vault"), request.getfixturevalue("context")
    return vault, vault.encrypt(_secret(), context) + b"\x00", context


def _other_context(component: str) -> Callable[[pytest.FixtureRequest], tuple[Any, bytes, Any]]:
    def build(request: pytest.FixtureRequest) -> tuple[Any, bytes, Any]:
        vault, context = request.getfixturevalue("vault"), request.getfixturevalue("context")
        blob = vault.encrypt(_secret(), context)
        values = {"table": context.table, "row_id": context.row_id, "field": context.field}
        values[component] = {
            "table": "other_table",
            "row_id": str(uuid.uuid4()),
            "field": "other_field",
        }[component]
        return vault, blob, SecretContext(**values)

    return build


def _swapped_wrapped_dek(request: pytest.FixtureRequest) -> tuple[Any, bytes, Any]:
    vault, context = request.getfixturevalue("vault"), request.getfixturevalue("context")
    secret = _secret()
    blob_a = vault.encrypt(secret, context)
    blob_b = vault.encrypt(secret, context)
    cut = blob_regions(blob_a)["data_nonce"].start
    return vault, blob_a[:cut] + blob_b[cut:], context


def _wrong_kek(request: pytest.FixtureRequest) -> tuple[Any, bytes, Any]:
    vault, context = request.getfixturevalue("vault"), request.getfixturevalue("context")
    material = request.getfixturevalue("kek_material")
    fake = request.getfixturevalue("fake_key_provider")
    wrong_vault = AesGcmSecretVault(
        fake({material.new_id: AESGCM.generate_key(bit_length=256)}, material.new_id)
    )
    return wrong_vault, vault.encrypt(_secret(), context), context


def _unknown_version(request: pytest.FixtureRequest) -> tuple[Any, bytes, Any]:
    vault, context = request.getfixturevalue("vault"), request.getfixturevalue("context")
    return vault, _put(vault.encrypt(_secret(), context), 0, 0x02), context


def _non_utf8_plaintext(request: pytest.FixtureRequest) -> tuple[Any, bytes, Any]:
    vault, context = request.getfixturevalue("vault"), request.getfixturevalue("context")
    material = request.getfixturevalue("kek_material")
    blob = build_v1_blob(
        material.new_id, material.by_id[material.new_id], b"\xff" + os.urandom(63), context
    )
    return vault, blob, context


def _malformed_kek_id(request: pytest.FixtureRequest) -> tuple[Any, bytes, Any]:
    vault, context = request.getfixturevalue("vault"), request.getfixturevalue("context")
    blob = vault.encrypt(_secret(), context)
    return vault, _replace_kek_id(blob, "k_-" + "0" * 16), context


def _aad_case(name: str) -> Callable[[pytest.FixtureRequest], tuple[Any, bytes, Any]]:
    """Blobs whose envelope or data tag only authenticates under a wrong AAD composition."""

    def build(request: pytest.FixtureRequest) -> tuple[Any, bytes, Any]:
        vault, context = request.getfixturevalue("vault"), request.getfixturevalue("context")
        material = request.getfixturevalue("kek_material")
        ctx = encode_context(context.table, context.row_id, context.field)
        other = encode_context(context.table, str(uuid.uuid4()), context.field)
        kek_id = material.new_id.encode("ascii")
        header = bytes([0x01, len(kek_id)]) + kek_id
        overrides = {
            "data-aad-other-context": {"data_aad": b"\x01" + other},
            "data-aad-without-version": {"data_aad": ctx},
            "data-aad-without-context": {"data_aad": b"\x01"},
            "wrap-aad-without-kek-id": {"wrap_aad": b"\x01" + ctx},
            "wrap-aad-other-context": {"wrap_aad": header + other},
        }[name]
        plaintext = ("S3NT-" + uuid.uuid4().hex).encode("utf-8")
        blob = build_v1_blob(
            material.new_id, material.by_id[material.new_id], plaintext, context, **overrides
        )
        return vault, blob, context

    return build


_AAD_CASES = [
    "data-aad-other-context",
    "data-aad-without-version",
    "data-aad-without-context",
    "wrap-aad-without-kek-id",
    "wrap-aad-other-context",
]

_INTEGRITY_FAILURE_CASES = [
    *(pytest.param(_aad_case(name), id=name) for name in _AAD_CASES),
    *(pytest.param(_tamper_case(name), id=f"tamper-{name}") for name in _TAMPERS),
    pytest.param(_malformed_kek_id, id="malformed-kek-id"),
    pytest.param(_truncated, id="truncated"),
    pytest.param(_extended, id="extended"),
    pytest.param(_other_context("table"), id="other-table"),
    pytest.param(_other_context("row_id"), id="other-row-id"),
    pytest.param(_other_context("field"), id="other-field"),
    pytest.param(_swapped_wrapped_dek, id="swapped-wrapped-dek"),
    pytest.param(_wrong_kek, id="wrong-kek"),
    pytest.param(_unknown_version, id="unknown-version"),
    pytest.param(_non_utf8_plaintext, id="non-utf8-plaintext"),
]


def _assert_decryption_fails(build: Callable[..., tuple[Any, bytes, Any]], request) -> None:
    vault, blob, context = build(request)
    with pytest.raises(SecretDecryptionError):
        vault.decrypt(blob, context)


# --- Round trip and layout --------------------------------------------------------------------


def test_encrypt_then_decrypt_returns_original_secret(vault: Any, context: Any) -> None:
    secret = _secret()

    result = vault.decrypt(vault.encrypt(secret, context), context)

    assert isinstance(result, SecretStr)
    assert result.get_secret_value() == secret.get_secret_value()


@settings(deadline=None)
@given(text=st.text(min_size=1, max_size=1024))
def test_roundtrip_property_for_arbitrary_secrets(vault: Any, context: Any, text: str) -> None:
    blob = vault.encrypt(SecretStr(text), context)

    assert vault.decrypt(blob, context).get_secret_value() == text


@pytest.mark.parametrize("text", ["a" * 4096, "\U0001f600" * 1024], ids=["ascii", "4-byte"])
def test_roundtrip_at_maximum_secret_size(vault: Any, context: Any, text: str) -> None:
    assert len(text.encode("utf-8")) == 4096

    blob = vault.encrypt(SecretStr(text), context)

    assert vault.decrypt(blob, context).get_secret_value() == text


def test_encrypting_same_secret_twice_yields_different_blobs(vault: Any, context: Any) -> None:
    secret = _secret()

    blob_a = vault.encrypt(secret, context)
    blob_b = vault.encrypt(secret, context)

    regions_a, regions_b = blob_regions(blob_a), blob_regions(blob_b)
    assert blob_a != blob_b
    for region in ("wrap_nonce", "wrapped_dek", "data_nonce", "ciphertext"):
        assert blob_a[regions_a[region]] != blob_b[regions_b[region]]


def test_blob_layout_has_version_kek_id_and_96_bit_nonces(
    vault: Any, context: Any, kek_material: Any
) -> None:
    plaintext = "S3NT-" + uuid.uuid4().hex

    blob = vault.encrypt(SecretStr(plaintext), context)

    regions = blob_regions(blob)
    kek_id = kek_material.new_id
    assert blob[0] == 0x01
    assert blob[1] == len(kek_id)
    assert blob[regions["kek_id"]] == kek_id.encode("ascii")
    assert len(blob[regions["wrap_nonce"]]) == 12
    assert len(blob[regions["wrapped_dek"]]) == 48
    assert len(blob[regions["data_nonce"]]) == 12
    assert len(blob[regions["ciphertext"]]) == len(plaintext.encode("utf-8")) + 16
    assert len(blob) == 2 + len(kek_id) + 72 + len(plaintext) + 16


# --- Tampering --------------------------------------------------------------------------------


@pytest.mark.parametrize("name", list(_TAMPERS))
def test_decrypt_rejects_tampering_in_every_blob_region(
    vault: Any, context: Any, kek_material: Any, name: str
) -> None:
    blob = _TAMPERS[name](vault.encrypt(_secret(), context), kek_material)

    with pytest.raises(SecretDecryptionError):
        vault.decrypt(blob, context)


def test_tampered_kek_id_outcomes(vault: Any, context: Any) -> None:
    blob = vault.encrypt(_secret(), context)

    with pytest.raises(SecretKeyUnavailableError):
        vault.decrypt(_replace_kek_id(blob, UNCONFIGURED_KEK_ID), context)
    with pytest.raises(SecretDecryptionError):
        vault.decrypt(_replace_kek_id(blob, "k_-" + "0" * 16), context)


@pytest.mark.parametrize("build", [_truncated, _extended], ids=["truncated", "extended"])
def test_decrypt_rejects_truncated_and_extended_blobs(request, build) -> None:
    _assert_decryption_fails(build, request)


@pytest.mark.parametrize("component", ["table", "row_id", "field"])
def test_decrypt_rejects_blob_under_other_context(request, component: str) -> None:
    _assert_decryption_fails(_other_context(component), request)


def test_decrypt_rejects_swapped_wrapped_dek_between_rows(request) -> None:
    _assert_decryption_fails(_swapped_wrapped_dek, request)


def test_decrypt_with_wrong_kek_raises_decryption_error(request) -> None:
    _assert_decryption_fails(_wrong_kek, request)


def test_unknown_version_is_rejected(request) -> None:
    _assert_decryption_fails(_unknown_version, request)


def test_decrypt_rejects_authenticated_non_utf8_plaintext(request) -> None:
    _assert_decryption_fails(_non_utf8_plaintext, request)


def test_hand_built_blob_with_spec_aads_decrypts(
    vault: Any, context: Any, kek_material: Any
) -> None:
    plaintext = "S3NT-" + uuid.uuid4().hex
    blob = build_v1_blob(
        kek_material.new_id,
        kek_material.by_id[kek_material.new_id],
        plaintext.encode("utf-8"),
        context,
    )

    assert vault.decrypt(blob, context).get_secret_value() == plaintext


@pytest.mark.parametrize("name", _AAD_CASES)
def test_decrypt_binds_context_version_and_kek_id_in_aads(request, name: str) -> None:
    _assert_decryption_fails(_aad_case(name), request)


@pytest.mark.parametrize("build", _INTEGRITY_FAILURE_CASES)
def test_all_integrity_failures_share_one_opaque_error(request, build) -> None:
    vault, blob, context = build(request)

    with pytest.raises(SecretDecryptionError) as exc_info:
        vault.decrypt(blob, context)

    assert type(exc_info.value) is SecretDecryptionError
    assert str(exc_info.value) == DECRYPTION_MESSAGE
    assert exc_info.value.__cause__ is None
    assert exc_info.value.__context__ is None


def test_unknown_kek_id_raises_key_unavailable(vault: Any, context: Any, kek_material: Any) -> None:
    foreign_key = AESGCM.generate_key(bit_length=256)
    plaintext = ("S3NT-" + uuid.uuid4().hex).encode("utf-8")
    blob = build_v1_blob(UNCONFIGURED_KEK_ID, foreign_key, plaintext, context)

    with pytest.raises(SecretKeyUnavailableError) as exc_info:
        vault.decrypt(blob, context)

    assert str(exc_info.value) == f"KEK not configured: {UNCONFIGURED_KEK_ID}"
    assert_no_leak(
        str(exc_info.value) + repr(exc_info.value),
        plaintext,
        foreign_key,
        *kek_material.by_id.values(),
    )


# --- Input validation -------------------------------------------------------------------------


@pytest.mark.parametrize(
    "value",
    ["", "S3NT-" + "a" * 4092, "S3NT-" + uuid.uuid4().hex + "\ud800"],
    ids=["empty", "4097-bytes", "lone-surrogate"],
)
def test_empty_oversized_or_invalid_utf8_secret_is_rejected(
    vault: Any, context: Any, value: str
) -> None:
    with pytest.raises(ValueError) as exc_info:
        vault.encrypt(SecretStr(value), context)

    assert exc_info.value.__cause__ is None
    assert exc_info.value.__context__ is None
    if value:
        assert_no_leak(str(exc_info.value) + repr(exc_info.value), value)


def test_context_encoding_is_unambiguous() -> None:
    first = encode_context("ab", "c", "d")
    second = encode_context("a", "bc", "d")

    assert first != second
    assert first == b"\x00\x02ab\x00\x01c\x00\x01d"


_VALID_ROW_ID = "0f8fad5b-d9cb-469f-a165-70867728950e"


@pytest.mark.parametrize(
    ("table", "row_id", "field"),
    [
        ("Broker", _VALID_ROW_ID, "api_secret"),
        ("1broker", _VALID_ROW_ID, "api_secret"),
        ("broker-connections", _VALID_ROW_ID, "api_secret"),
        ("b" * 64, _VALID_ROW_ID, "api_secret"),
        ("", _VALID_ROW_ID, "api_secret"),
        ("broker\n", _VALID_ROW_ID, "api_secret"),
        ("broker", _VALID_ROW_ID, "ApiSecret"),
        ("broker", _VALID_ROW_ID, "_secret"),
        ("broker", _VALID_ROW_ID, "f" * 64),
        ("broker", _VALID_ROW_ID.upper(), "api_secret"),
        ("broker", _VALID_ROW_ID.replace("-", ""), "api_secret"),
        ("broker", "{" + _VALID_ROW_ID + "}", "api_secret"),
        ("broker", _VALID_ROW_ID + "\n", "api_secret"),
    ],
)
def test_context_rejects_invalid_components(table: str, row_id: str, field: str) -> None:
    with pytest.raises(ValueError):
        SecretContext(table, row_id, field)


def test_context_accepts_boundary_components() -> None:
    context = SecretContext("b" * 63, _VALID_ROW_ID, "f")

    assert (context.table, context.row_id, context.field) == ("b" * 63, _VALID_ROW_ID, "f")


# --- Object hygiene ---------------------------------------------------------------------------


def test_vault_repr_hides_key_material(vault: Any, kek_material: Any) -> None:
    assert_no_leak(repr(vault) + str(vault), *kek_material.by_id.values())


@pytest.mark.parametrize("operation", [pickle.dumps, copy.copy, copy.deepcopy])
def test_vault_refuses_pickling_and_copy(vault: Any, operation: Callable[[Any], Any]) -> None:
    with pytest.raises(TypeError):
        operation(vault)


_SENTINEL = "S3NT-" + uuid.uuid4().hex

_WRONG_TYPE_CASES = [
    pytest.param(
        lambda v, c, b: v.encrypt(_SENTINEL, c), "secret must be SecretStr", id="encrypt-str"
    ),
    pytest.param(
        lambda v, c, b: v.encrypt(SecretStr(_SENTINEL), (c.table, c.row_id, c.field)),
        "context must be SecretContext",
        id="encrypt-tuple-context",
    ),
    pytest.param(
        lambda v, c, b: v.decrypt(bytearray(b), c), "blob must be bytes", id="decrypt-bytearray"
    ),
    pytest.param(
        lambda v, c, b: v.decrypt(b, (c.table, c.row_id, c.field)),
        "context must be SecretContext",
        id="decrypt-tuple-context",
    ),
    pytest.param(
        lambda v, c, b: v.rewrap(bytearray(b), c), "blob must be bytes", id="rewrap-bytearray"
    ),
    pytest.param(
        lambda v, c, b: v.kek_id_of(bytearray(b)), "blob must be bytes", id="kek-id-of-bytearray"
    ),
    pytest.param(
        lambda v, c, b: v.rewrap(b, c, expected_active_kek_id=_SENTINEL.encode()),
        "expected_active_kek_id must be str or None",
        id="rewrap-bytes-expected-id",
    ),
    pytest.param(
        lambda v, c, b: SecretContext(_SENTINEL.encode(), c.row_id, c.field),
        "table must be str",
        id="context-table-bytes",
    ),
    pytest.param(
        lambda v, c, b: SecretContext(c.table, uuid.UUID(c.row_id), c.field),
        "row_id must be str",
        id="context-row-id-uuid",
    ),
    pytest.param(
        lambda v, c, b: SecretContext(c.table, c.row_id, None),
        "field must be str",
        id="context-field-none",
    ),
]


@pytest.mark.parametrize(("call", "message"), _WRONG_TYPE_CASES)
def test_wrong_argument_types_raise_type_error(
    vault: Any, context: Any, call: Callable[..., Any], message: str
) -> None:
    blob = vault.encrypt(SecretStr(_SENTINEL), context)

    with pytest.raises(TypeError) as exc_info:
        call(vault, context, blob)

    assert str(exc_info.value) == message
    assert_no_leak(str(exc_info.value), _SENTINEL)


def test_vault_errors_survive_pickling() -> None:
    kek_id = UNCONFIGURED_KEK_ID

    # Round trip of objects this test just created: no untrusted data is unpickled.
    decryption = pickle.loads(pickle.dumps(SecretDecryptionError()))  # noqa: S301
    unavailable = pickle.loads(pickle.dumps(SecretKeyUnavailableError(kek_id)))  # noqa: S301

    assert type(decryption) is SecretDecryptionError
    assert str(decryption) == DECRYPTION_MESSAGE
    assert type(unavailable) is SecretKeyUnavailableError
    assert str(unavailable) == f"KEK not configured: {kek_id}"
    assert unavailable.kek_id == kek_id
