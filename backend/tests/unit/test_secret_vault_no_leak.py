"""No sensitive material in logs, exceptions or traceback frames (L-02, T-1.1.7, V5)."""

from __future__ import annotations

import logging
import os
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from app.infrastructure.security import key_provider as key_provider_module
from app.infrastructure.security import secret_vault as secret_vault_module
from app.infrastructure.security.key_provider import EnvKeyProvider
from app.services.ports.secret_vault import (
    SecretDecryptionError,
    SecretKeyUnavailableError,
    SecretVaultConfigurationError,
)
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from pydantic import SecretStr

from tests.unit.secret_vault_helpers import (
    assert_no_leak,
    blob_regions,
    build_v1_blob,
    vault_frames,
)

pytestmark = pytest.mark.unit

UNCONFIGURED_KEK_ID = "kc-" + "0" * 16
VAULT_MODULES = (secret_vault_module, key_provider_module)
consumer_logger = logging.getLogger("tests.secret_vault.consumer")


def _flip(blob: bytes, index: int) -> bytes:
    mutated = bytearray(blob)
    mutated[index] ^= 0x01
    return bytes(mutated)


class _Scenario:
    """Runtime material for one test: a sentinel secret, the blobs and every needle."""

    def __init__(self, vault: Any, previous_vault: Any, context: Any, kek_material: Any) -> None:
        self.vault = vault
        self.context = context
        self.secret = "S3NT-" + uuid.uuid4().hex
        self.non_utf8 = b"\xff" + os.urandom(63)
        self.foreign_key = AESGCM.generate_key(bit_length=256)
        self.blob = vault.encrypt(SecretStr(self.secret), context)
        self.old_blob = previous_vault.encrypt(SecretStr(self.secret), context)
        self.tampered = _flip(self.blob, blob_regions(self.blob)["ciphertext"].start)
        self.bad_envelope = _flip(self.old_blob, blob_regions(self.old_blob)["wrapped_dek"].start)
        self.non_utf8_blob = build_v1_blob(
            kek_material.new_id, kek_material.by_id[kek_material.new_id], self.non_utf8, context
        )
        self.unconfigured_blob = build_v1_blob(
            UNCONFIGURED_KEK_ID, self.foreign_key, self.secret.encode("utf-8"), context
        )
        self.old_kek_id = kek_material.old_id
        self.kek_values = tuple(kek_material.by_id.values())

    def failing_calls(self) -> list[tuple[str, Callable[[], Any], type[Exception]]]:
        v, c = self.vault, self.context
        return [
            ("integrity", lambda: v.decrypt(self.tampered, c), SecretDecryptionError),
            ("non-utf8", lambda: v.decrypt(self.non_utf8_blob, c), SecretDecryptionError),
            (
                "unavailable",
                lambda: v.decrypt(self.unconfigured_blob, c),
                SecretKeyUnavailableError,
            ),
            ("oversized", lambda: v.encrypt(SecretStr(self.secret * 200), c), ValueError),
            ("surrogate", lambda: v.encrypt(SecretStr(self.secret + "\ud800"), c), ValueError),
            (
                "expected-id",
                lambda: v.rewrap(self.blob, c, expected_active_kek_id=self.old_kek_id),
                SecretVaultConfigurationError,
            ),
            ("rewrap-integrity", lambda: v.rewrap(self.bad_envelope, c), SecretDecryptionError),
        ]

    def needles(self, recorder: Any) -> tuple[bytes | str, ...]:
        return (
            self.secret,
            self.non_utf8,
            self.foreign_key,
            *self.kek_values,
            *recorder.keys,
            *recorder.deks,
        )


@pytest.fixture
def scenario(vault, previous_vault, context, kek_material, recording_aesgcm) -> _Scenario:
    return _Scenario(vault, previous_vault, context, kek_material)


def _is_vault_path(pathname: str) -> bool:
    targets = {Path(module.__file__).resolve() for module in VAULT_MODULES}
    return Path(pathname).resolve() in targets


def test_vault_emits_no_log_records(caplog, scenario: _Scenario, make_settings) -> None:
    caplog.set_level(logging.DEBUG)
    v, c = scenario.vault, scenario.context

    v.decrypt(v.encrypt(SecretStr(scenario.secret), c), c)
    v.rewrap(scenario.old_blob, c)
    v.kek_id_of(scenario.blob)
    for _name, call, expected in scenario.failing_calls():
        with pytest.raises(expected):
            call()
    with pytest.raises(SecretVaultConfigurationError):
        EnvKeyProvider.from_settings(make_settings("not-a-valid-list", None))

    assert not [record for record in caplog.records if _is_vault_path(record.pathname)]


def _exception_chain(exc: BaseException) -> list[BaseException]:
    chain: list[BaseException] = []
    pending: list[BaseException | None] = [exc]
    while pending:
        current = pending.pop()
        if current is None or any(current is seen for seen in chain):
            continue
        chain.append(current)
        pending.extend([current.__cause__, current.__context__])
    return chain


def test_no_secret_material_in_any_log_or_exception(
    caplog, scenario: _Scenario, recording_aesgcm
) -> None:
    caplog.set_level(logging.DEBUG)
    raised: list[BaseException] = []

    for name, call, expected in scenario.failing_calls():
        try:
            call()
        except expected as exc:
            consumer_logger.exception("vault operation failed: %s", name)
            raised.append(exc)
        else:
            pytest.fail(f"{name} did not raise")

    inspected = [caplog.text]
    for record in caplog.records:
        inspected.extend([record.getMessage(), record.exc_text or ""])
    for exc in raised:
        for link in _exception_chain(exc):
            inspected.extend([str(link), repr(link)])
    text = "\n".join(inspected)
    assert len(raised) == len(scenario.failing_calls())
    assert_no_leak(text, *scenario.needles(recording_aesgcm))
    assert_no_leak(text, scenario.blob, scenario.tampered, scenario.non_utf8_blob)


def _assert_frames_clean(exc_info: pytest.ExceptionInfo, needles: tuple[Any, ...]) -> None:
    frames = vault_frames(exc_info.tb, VAULT_MODULES)
    assert frames, "no frame of the vault or its key provider was inspected"
    for frame in frames:
        for value in frame.f_locals.values():
            assert_no_leak(repr(value), *needles)


def test_traceback_frames_hold_no_key_material(scenario: _Scenario, recording_aesgcm) -> None:
    for _name, call, expected in scenario.failing_calls():
        with pytest.raises(expected) as exc_info:
            call()
        _assert_frames_clean(exc_info, scenario.needles(recording_aesgcm))

    v, c = scenario.vault, scenario.context
    injected = [
        ("unwrap", lambda: v.decrypt(scenario.blob, c)),
        ("unwrap", lambda: v.rewrap(scenario.old_blob, c)),
        ("data", lambda: v.decrypt(scenario.blob, c)),
    ]
    for fail_on, call in injected:
        recording_aesgcm.fail_on = fail_on
        with pytest.raises(RuntimeError) as exc_info:
            call()
        recording_aesgcm.fail_on = None
        _assert_frames_clean(exc_info, scenario.needles(recording_aesgcm))


def test_decrypt_returns_masked_secretstr(vault, context) -> None:
    result = vault.decrypt(vault.encrypt(SecretStr("S3NT-" + uuid.uuid4().hex), context), context)

    assert repr(result) == "SecretStr('**********')"
    assert str(result) == "**********"
