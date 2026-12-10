"""KEK configuration and EnvKeyProvider validation (L-02, T-1.1.7).

This file does not import the adapter, so it can pass before ``secret_vault.py`` exists.
"""

from __future__ import annotations

import base64
import copy
import os
import pickle
from collections.abc import Callable
from typing import Any

import pytest
from app.infrastructure.security import key_provider as key_provider_module
from app.infrastructure.security.key_provider import (
    EnvKeyProvider,
    generate_kek_entry,
    kek_id_for,
)
from app.services.ports.secret_vault import (
    SecretKeyUnavailableError,
    SecretVaultConfigurationError,
)
from pydantic import SecretBytes

from tests.unit.secret_vault_helpers import assert_no_leak, format_keks, vault_frames

pytestmark = pytest.mark.unit


def _b64(key: bytes) -> str:
    return base64.b64encode(key).decode()


def test_provider_loads_active_and_previous_keks(make_settings, kek_material) -> None:
    settings = make_settings(format_keks(kek_material.by_id), kek_material.new_id)

    provider = EnvKeyProvider.from_settings(settings)

    assert provider.active_kek_id == kek_material.new_id
    assert provider.kek_ids == frozenset({kek_material.new_id, kek_material.old_id})
    for kek_id, key in kek_material.by_id.items():
        loaded = provider.get_kek(kek_id)
        assert isinstance(loaded, SecretBytes)
        assert loaded.get_secret_value() == key


# Each case returns (SECRET_VAULT_KEKS, SECRET_VAULT_ACTIVE_KEK_ID, extra keys to search for).
_ConfigCase = Callable[[Any], tuple[str | None, str | None, tuple[bytes, ...]]]


def _with_entry(material: Any, entry: str, *extra: bytes) -> tuple[str, str, tuple[bytes, ...]]:
    return f"{format_keks(material.by_id)},{entry}", material.new_id, extra


def _sized_key_case(size: int) -> _ConfigCase:
    def build(m: Any) -> tuple[str, str, tuple[bytes, ...]]:
        key = os.urandom(size)
        kek_id = kek_id_for("kc", SecretBytes(key))
        return _with_entry(m, f"{kek_id}:{_b64(key)}", key)

    return build


def _base64_case(mangle: Callable[[str], str]) -> _ConfigCase:
    def build(m: Any) -> tuple[str, str, tuple[bytes, ...]]:
        key = os.urandom(32)
        kek_id = kek_id_for("kc", SecretBytes(key))
        return _with_entry(m, f"{kek_id}:{mangle(_b64(key))}", key)

    return build


def _same_key_two_prefixes(m: Any) -> tuple[str, str, tuple[bytes, ...]]:
    key = m.by_id[m.new_id]
    return _with_entry(m, f"{kek_id_for('kc', SecretBytes(key))}:{_b64(key)}")


_INVALID_CONFIG_CASES: list[Any] = [
    pytest.param(_base64_case(lambda s: s[:-4] + "*" + s[-3:]), id="invalid-base64"),
    pytest.param(_base64_case(lambda s: s.rstrip("=")), id="missing-padding"),
    pytest.param(_base64_case(lambda s: s[:20] + " " + s[20:]), id="space-in-key"),
    pytest.param(_base64_case(lambda s: s[:20] + "\n" + s[20:]), id="newline-in-key"),
    pytest.param(_sized_key_case(16), id="key-16-bytes"),
    pytest.param(_sized_key_case(33), id="key-33-bytes"),
    pytest.param(
        lambda m: (format_keks(m.by_id).replace(",", ",,"), m.new_id, ()), id="empty-entry"
    ),
    pytest.param(lambda m: (format_keks(m.by_id) + ",", m.new_id, ()), id="trailing-comma"),
    pytest.param(
        lambda m: (format_keks(m.by_id).replace(":", "", 1), m.new_id, ()), id="entry-without-colon"
    ),
    pytest.param(
        lambda m: _with_entry(m, f"KC-{'0' * 16}:{_b64(os.urandom(32))}"), id="uppercase-id"
    ),
    pytest.param(lambda m: _with_entry(m, f":{_b64(os.urandom(32))}"), id="empty-id"),
    pytest.param(
        lambda m: _with_entry(m, f"{'k' * 16}-{'0' * 16}:{_b64(os.urandom(32))}"),
        id="prefix-too-long",
    ),
    pytest.param(
        lambda m: _with_entry(m, f"{m.new_id}:{_b64(m.by_id[m.new_id])}"), id="repeated-id"
    ),
    pytest.param(_same_key_two_prefixes, id="same-key-two-prefixes"),
    pytest.param(lambda m: (format_keks(m.by_id), None, ()), id="active-id-unset"),
    pytest.param(lambda m: (format_keks(m.by_id), "", ()), id="active-id-empty"),
    pytest.param(
        lambda m: (format_keks(m.by_id), "kz-" + "0" * 16, ()), id="active-id-not-configured"
    ),
    pytest.param(lambda m: (None, m.new_id, ()), id="keks-none"),
    pytest.param(lambda m: ("", m.new_id, ()), id="keks-empty"),
]


@pytest.mark.parametrize("build", _INVALID_CONFIG_CASES)
def test_provider_rejects_invalid_configuration(make_settings, kek_material, build) -> None:
    keks, active_kek_id, extra_keys = build(kek_material)

    with pytest.raises(SecretVaultConfigurationError) as exc_info:
        EnvKeyProvider.from_settings(make_settings(keks, active_kek_id))

    if keks:
        assert_no_leak(
            str(exc_info.value) + repr(exc_info.value),
            keks,
            *(_b64(key) for key in (*kek_material.by_id.values(), *extra_keys)),
        )


@pytest.mark.parametrize(
    "make_kek_id",
    [
        lambda key: "ka-" + "0" * 16,
        lambda key: kek_id_for("ka", SecretBytes(key))[:-1] + "x",
        lambda key: "ka",
        lambda key: kek_id_for("ka", SecretBytes(key)).upper(),
    ],
    ids=["wrong-fingerprint", "non-hex-fingerprint", "no-fingerprint", "uppercase"],
)
def test_provider_rejects_kek_id_with_wrong_fingerprint(make_settings, make_kek_id) -> None:
    key = os.urandom(32)
    kek_id = make_kek_id(key)

    with pytest.raises(SecretVaultConfigurationError) as exc_info:
        EnvKeyProvider.from_settings(make_settings(f"{kek_id}:{_b64(key)}", kek_id))

    assert_no_leak(str(exc_info.value) + repr(exc_info.value), kek_id, key)


def test_generated_kek_entry_is_accepted(make_settings) -> None:
    entry = generate_kek_entry("k2026-12")
    kek_id, separator, encoded_key = entry.partition(":")

    provider = EnvKeyProvider.from_settings(make_settings(entry, kek_id))

    assert separator == ":"
    assert provider.active_kek_id == kek_id
    assert kek_id == kek_id_for("k2026-12", SecretBytes(base64.b64decode(encoded_key)))


@pytest.mark.parametrize("prefix", ["", "K2026", "k_2026", "k" * 16, "k2026\n"])
def test_invalid_prefix_is_rejected(prefix: str) -> None:
    with pytest.raises(ValueError):
        kek_id_for(prefix, SecretBytes(os.urandom(32)))
    with pytest.raises(ValueError):
        generate_kek_entry(prefix)


def test_kek_id_for_requires_secret_bytes() -> None:
    key = os.urandom(32)

    with pytest.raises(TypeError) as exc_info:
        kek_id_for("ka", key)

    assert str(exc_info.value) == "key must be SecretBytes"


@pytest.mark.parametrize("corruption", ["non-ascii", "invalid-base64"])
def test_provider_errors_hold_no_key_material(make_settings, kek_material, corruption) -> None:
    good = format_keks(kek_material.by_id)
    keks = good + "é" if corruption == "non-ascii" else good[:-2] + "*="

    with pytest.raises(SecretVaultConfigurationError) as exc_info:
        EnvKeyProvider.from_settings(make_settings(keks, kek_material.new_id))

    assert exc_info.value.__cause__ is None
    assert exc_info.value.__context__ is None
    frames = vault_frames(exc_info.tb, (key_provider_module,))
    assert frames, "no frame of the key provider was inspected"
    needles = (keks, *kek_material.by_id.values())
    for frame in frames:
        for value in frame.f_locals.values():
            assert_no_leak(repr(value), *needles)


def test_get_kek_with_unconfigured_id_raises_key_unavailable(make_settings, kek_material) -> None:
    provider = EnvKeyProvider.from_settings(
        make_settings(format_keks(kek_material.by_id), kek_material.new_id)
    )
    unknown = "kz-" + "0" * 16

    with pytest.raises(SecretKeyUnavailableError) as exc_info:
        provider.get_kek(unknown)

    assert str(exc_info.value) == f"KEK not configured: {unknown}"


def test_provider_repr_hides_key_material(make_settings, kek_material) -> None:
    keks = format_keks(kek_material.by_id)
    provider = EnvKeyProvider.from_settings(make_settings(keks, kek_material.new_id))

    assert_no_leak(repr(provider) + str(provider), keks, *kek_material.by_id.values())


@pytest.mark.parametrize("operation", [pickle.dumps, copy.copy, copy.deepcopy])
def test_provider_refuses_pickling_and_copy(make_settings, kek_material, operation) -> None:
    provider = EnvKeyProvider.from_settings(
        make_settings(format_keks(kek_material.by_id), kek_material.new_id)
    )

    with pytest.raises(TypeError):
        operation(provider)


def test_settings_dump_masks_keks(make_settings, kek_material) -> None:
    keks = format_keks(kek_material.by_id)

    settings = make_settings(keks, kek_material.new_id)

    assert_no_leak(str(settings.model_dump()) + repr(settings), keks, *kek_material.by_id.values())
