"""Helpers shared by the SecretVault tests (L-02, T-1.1.7).

Application modules are imported inside each function, so ``test_secret_vault_keys.py`` can
import this file before the adapter module exists.
"""

from __future__ import annotations

import base64
import os
from pathlib import Path
from types import FrameType, ModuleType, TracebackType
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from app.services.ports.secret_vault import SecretContext

BLOB_VERSION = 0x01
NONCE_LEN = 12
WRAPPED_DEK_LEN = 48


def assert_no_leak(text: str, *needles: bytes | bytearray | str) -> None:
    """Fail if ``text`` contains any needle as text, escaped bytes, hex or base64."""
    for needle in needles:
        if not needle:
            continue
        raw = needle.encode("utf-8", "surrogatepass") if isinstance(needle, str) else bytes(needle)
        forms = [
            repr(raw)[2:-1],
            raw.hex(),
            raw.hex().upper(),
            base64.b64encode(raw).decode().rstrip("="),
            base64.urlsafe_b64encode(raw).decode().rstrip("="),
        ]
        if isinstance(needle, str):
            forms.append(needle)
        for form in forms:
            assert form not in text, "sensitive material found in inspected text"


def vault_frames(tb: TracebackType | None, modules: tuple[ModuleType, ...]) -> list[FrameType]:
    """Return the traceback frames whose code lives in one of ``modules``."""
    targets = {Path(module.__file__).resolve() for module in modules if module.__file__}
    frames: list[FrameType] = []
    while tb is not None:
        if Path(tb.tb_frame.f_code.co_filename).resolve() in targets:
            frames.append(tb.tb_frame)
        tb = tb.tb_next
    return frames


def blob_regions(blob: bytes) -> dict[str, slice]:
    """Map each field of a version 1 blob to its slice."""
    kek_id_len = blob[1]
    wrap_nonce_start = 2 + kek_id_len
    wrapped_dek_start = wrap_nonce_start + NONCE_LEN
    data_nonce_start = wrapped_dek_start + WRAPPED_DEK_LEN
    ciphertext_start = data_nonce_start + NONCE_LEN
    return {
        "version": slice(0, 1),
        "kek_id_len": slice(1, 2),
        "kek_id": slice(2, wrap_nonce_start),
        "wrap_nonce": slice(wrap_nonce_start, wrapped_dek_start),
        "wrapped_dek": slice(wrapped_dek_start, data_nonce_start),
        "data_nonce": slice(data_nonce_start, ciphertext_start),
        "ciphertext": slice(ciphertext_start, len(blob)),
    }


def format_keks(entries: dict[str, bytes]) -> str:
    """Render ``kek_id -> key`` pairs in the ``SECRET_VAULT_KEKS`` format."""
    return ",".join(f"{kek_id}:{base64.b64encode(key).decode()}" for kek_id, key in entries.items())


def build_v1_blob(
    kek_id: str,
    kek: bytes,
    plaintext: bytes,
    context: SecretContext,
    *,
    wrap_aad: bytes | None = None,
    data_aad: bytes | None = None,
) -> bytes:
    """Build a version 1 blob by hand, independently of the adapter's encrypt path.

    ``wrap_aad`` and ``data_aad`` replace the spec AADs, to build blobs that only a vault with
    a wrong AAD composition would accept.
    """
    from app.infrastructure.security.secret_vault import encode_context
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    encoded_context = encode_context(context.table, context.row_id, context.field)
    header = bytes([BLOB_VERSION, len(kek_id)]) + kek_id.encode("ascii")
    if wrap_aad is None:
        wrap_aad = header + encoded_context
    if data_aad is None:
        data_aad = bytes([BLOB_VERSION]) + encoded_context
    dek = AESGCM.generate_key(bit_length=256)
    wrap_nonce = os.urandom(NONCE_LEN)
    wrapped_dek = AESGCM(kek).encrypt(wrap_nonce, dek, wrap_aad)
    data_nonce = os.urandom(NONCE_LEN)
    ciphertext = AESGCM(dek).encrypt(data_nonce, plaintext, data_aad)
    return header + wrap_nonce + wrapped_dek + data_nonce + ciphertext
